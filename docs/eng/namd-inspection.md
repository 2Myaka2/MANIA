# NAMD input inspection and external subsets

[Conditional exports and prepared segments](reconstruction.md) describes the separate Exploratory run configurations v6 and v5. Conditional runs have no method presets.

Use this source build of Core with the approved MDAnalysis extra. `mania inspect` reads one explicit PSF and one DCD independently. Its report distinguishes topology, coordinate-slot order, chemistry, frame lineage, physical time and PBC suitability. A report contains observations and recovery actions. For a verified derivative, choose an explicit Exploratory time policy.

<a id="native-preparation"></a>
## Prepare a full native NAMD 3.0.3 trajectory

Use one original full-system PSF, its initialization PDB, its single original DCD, a literal configuration, the complete NAMD log and the parameter files actually declared by that configuration. Give each independent run its own input, evidence and result directory. This profile covers fresh production starting at step zero with a positive `numsteps`. The local topology and trajectory must have the supported .psf and .dcd suffixes. The initialization check compares ordered atom and residue names, residue numbers and insertion codes, and segment identity where the files establish it. PDB chain labels and PSF segment names have distinct meanings. Unresolvable residue numbering or segment identity blocks the order claim. Independent clock evidence remains in the draft. Exports and multi-segment inputs have separate evidence requirements. [Export inspection](#synthetic) · [Segment verification](#verified-segments)

### Synthetic walkthrough

Start in the source directory that matches your installed Core wheel and activate its approved MD environment. The generator creates two artificial archives with five and six atoms, respectively. Their parameter declarations are identical, including a repeated source. The generator explicitly defines type `QO` as oxygen. Supply your own evidence and attribution when reviewing a real assignment. [Synthetic generator](../../examples/prepare_native_fixture.py)

```sh
set -eu
source_dir="$PWD"
lab=$(mktemp -d)
cd "$lab"
python -I -B "$source_dir/examples/prepare_native_fixture.py" "$lab/archive"
python -I -B - "$lab/archive/sample-a/input.conf" <<'PY'
from pathlib import Path
import sys

config = Path(sys.argv[1])
text = config.read_text(encoding="utf-8")
config.write_text(
    text.replace("numsteps 50000000\n", "numsteps 50000000;# fixture\n"),
    encoding="utf-8",
)
PY
for system in sample-a sample-b; do
  mania prepare-native discover --system "$system" --inputs "$lab/archive/$system" \
    --parameters "$lab/archive/shared" > "$system-discovery.json"
  code=0
  mania prepare-native prepare --system "$system" --inputs "$lab/archive/$system" \
    --parameters "$lab/archive/shared" --reviewer "fixture operator" \
    --link-evidence "The fixture generator records the original roles and destinations." \
    --output "$lab/draft-$system" --results "$lab/results-$system" || code=$?
  test "$code" -eq 3
  test ! -e "$lab/draft-$system/RUN.yaml"
  test ! -e "$lab/results-$system"
done
mania prepare-native review --draft "$lab/draft-sample-a/readiness.json" \
  --type QO --element O --reviewer "fixture operator" \
  --rationale "The synthetic fixture defines QO as oxygen." --output "$lab/oxygen.json"
for system in sample-a sample-b; do
  mania prepare-native resume --draft "$lab/draft-$system/readiness.json" \
    --review "$lab/oxygen.json" --output "$lab/ready-$system" --results "$lab/results-$system"
  run_yaml="$lab/ready-$system/RUN.yaml"
  mania inspect --config "$run_yaml" --preflight --format json > "$system-inspect.json"
  mania run --config "$run_yaml" --dry-run --format json > "$system-plan.json"
  mania prepare-native revalidate --config "$run_yaml"
  test ! -e "$lab/results-$system"
done
```

Discovery lists candidates and literal declarations with `verification=discovery_only` and `requires_full_preparation=true`. The first complete scan returns 3 and stores `readiness.txt` and `readiness.json` in the draft directory. Both drafts report 1,000 actual writes and one unresolved atom type. The synthetic comment changes the first configuration’s bytes while the verified clock retains the same values. Review one type at a time. Repeat `--review FILE` for several receipts. Resume checks the ordered source identities, citations and scope before reusing a decision and issues a control for each particular PSF. Conflicting definitions, unsupported tokens and missing definitions require source correction. Each invocation publishes into a fresh directory. An interrupted or refused generation leaves earlier generations available.

The v3 readiness draft distinguishes the files seen during preparation from the file identities covered by the reviewer’s source confirmation. The confirmation roster is in `readiness.json` under `source_confirmation.sources`. The chemistry review command reopens the PSF, the ordered parameter files and prior receipts, checks the displayed citations and issues a v2 receipt. Keep the receipt files when resuming a partial draft. Each prepared PSF gets its own v3 element control. Start a fresh `prepare` for older v1 or v2 readiness drafts. An existing v2 chemistry receipt can be reused when its type, ordered sources and citations still match. Candidate v1 chemistry receipts require a fresh human review.

A previously missing file can complete a request whose other source mappings still hold. Its first observation leaves the original reviewer’s roster intact. A blocked retry remembers a newly supplied file even while another required source is missing. To continue, restore the observed bytes or, with all required sources available, verify the current mapping and pass both `--reviewer` and `--link-evidence` to `resume` in a fresh output directory. A renewal attempted while a previously observed required source is absent keeps the earlier confirmation. You can also start a fresh `prepare`.

Each reviewed directory contains `bindings.json`, `time.json`, `elements.json`, `RUN.yaml` and both readiness reports. Preparation runs configured preflight and dry-run on the generated YAML. Both return 0 for each fixture. Read the method roster and deferred checks. Clustering on the fingerprint basis requires fingerprints, and the PCA basis also requires PCA. Opening a saved inspection checks the consistency of those recorded decisions offline. Contacts and static RIN are planned. Rg needs an explicit selection. Periodicity, a valid cell and suitability for an analysis are separate properties. Every periodic frame is checked for readable finite XYZ, cell presence, positive lengths and physically possible angles. Invalid and ambiguous cells have file indexes in the report. The generated system uses `mode: exploratory` and `pbc.mode: unverified`. Scientific qualification remains `SCIENTIFIC_VALIDATION_NOT_PERFORMED`, with `PBC_UNVERIFIED` and `authoritative_release_eligible=false`.

### Historical paths, chemistry and selections

Name the run directory with `--inputs` and the parameter directory with `--parameters`. Use `--config-file` or `--log-file` for an ambiguous directory listing. The complete scan obtains the original configuration location from the invocation. Supply `--original-config /archive/run/input.conf` when the log gives only a relative name and its base is unknown. A literal `cwd` applies in the historical configuration directory. The program treats historical names as evidence and opens only local files in the selected directories. For a preserved subtree use `--directory-bind /archive/run/inputs local-inputs`. For a flattened or renamed source use, for example, `--bind dcdfile dcd/production.dcd local.dcd`. File roles are `structure`, `coordinates`, `dcdfile` and `parameters`. The middle operand is the exact original token. Ambiguous candidates need a specific binding. Supply an attributable `--reviewer` and `--link-evidence` describing the retained mapping for moved sources. A current checksum identifies the available bytes. Historical origin also depends on the retained custody evidence.

Only declared parameter files contribute `MASS` evidence. The review cites the exact type and source lines. The composition inventory uses MDAnalysis protein, water and nucleic selections, reporting nucleic residues under other. A single-atom residue with reviewed or directly assigned Na or Cl qualifies for the default ion inventory. Specify known topology selections with repeated `--component CATEGORY SELECTION` for `ions`, `lipids`, `carbohydrates` or `other`. Each category includes an exact reusable MDAnalysis residue selection, and the all row counts distinct segments across the full system. Partial, overlapping and unmatched residues are unclassified. Zero assigned lipids or carbohydrates with unclassified residues leaves their presence unresolved. Partner analyses also require the controller's explicit partner metadata, time windows and source identity.

Use one leading slash for an absolute historical path. A root beginning with `//` is ambiguous in a declaration, log record, historical base or relocation override. Equivalent relative spellings such as `direct.prm` and `./direct.prm` can name the same file. Repeated declarations preserve their lines and order. A truncated DCD title alone cannot distinguish full filenames with the same prefix. Reserved log claims about the engine, configuration, input roles, selection or continuation must use the supported syntax. A malformed claim such as `Info:DCD SELECTION protein` blocks the affected proof. Ordinary logs, supported node-zero forms and valid periodic checkpoint output remain usable.

Configuration and invocation diagnostics use `config` or `log` and give the
one-based line number when available. They name a recognized directive or claim
where useful. Consult the indicated original locally. The private
`readiness.json` retains the source mapping and exact chemistry citations. An
explicit error marker and missing invocation evidence have separate diagnostics.

For the initialization coordinates role, `.coor` is an unsupported local suffix
regardless of case. The issue identifies the requested role. The suffix check
establishes only that this candidate cannot supply the role under this profile.
File contents and origin remain unverified. Missing, ambiguous and inaccessible
candidates have their own diagnostics. When `coordinates` is missing, recover
the original initialization PDB or identify a relocated original with
`--bind coordinates ORIGINAL LOCAL` and the applicable linkage evidence. Use a
fresh `prepare` for a new binding. If the exact original is restored to the
existing layout, use `resume` with a fresh output directory. Counts, a current
digest and matching DCD writes leave the connection between PSF slots and the
historical initialization unresolved. A contradictory PDB blocks order even
when the clock and chemistry are verified. An unresolved draft has
`status: blocked`, `native_order: false`, and null `configured_preflight` and
`dry_run` fields when those checks were never called. It can retain the verified
`clock` and reviewed `chemistry` without producing `RUN.yaml`, runnable controls
or a result directory.

### Literal and verification limits

The following case-insensitive directives accept one literal value, except for the three-component cell vectors and origin. Each `parameters` occurrence contributes a file in its original position. The two scaling spellings name a single field. Use finite decimal literals of at most 40 characters, integer counts and boolean literals (`on/off`, `yes/no`, `true/false`, `1/0`). Use one statement per line, optionally followed by a plain comment or terminal `;#` comment. Executable Tcl, substitutions, continuations, repeated singletons, multiple configuration files, a scripted `run` and restart initialization are outside this profile.

| Explicit path | Literal comments and initial step | Order evidence |
| --- | --- | --- |
| Legacy native controls and legacy parent-order check | Ordinary `#` comments are supported. A terminal `;#` on a required clock field is outside the v1 time contract. The parent-order check refuses terminal `;#` statements. `firsttimestep` must be explicit, including a nonzero start when the historical bounds are satisfied. | The original config, matching log and native DCD header must satisfy the particular legacy proof. |
| `mania prepare-native` with `native_3_0_3` | Ordinary `#` and terminal `;#` comments are supported. An omitted initial step needs versioned corroboration for the fresh step-zero interval. | Requires the declared initialization PDB, its PSF order check and the original source linkage. |
| [Verified segments](#verified-segments) | The separately selected segmented contract interprets its own ordered `run` commands and initialization evidence. | Segment lineage and the configured coordinate proof govern admission. |

In `native_3_0_3`, `numsteps 40;# note` and `numsteps 40 ;# note` give the same
literal value. Both endings produce `config_unsupported` in legacy inspection.
Even with a v1 time control bound to those exact bytes, inspection reports an
invalid clock and unverified order. `numsteps 40; # note` leaves a statement
separator and is rejected under both contracts, as is `numsteps 40; run 20 ;# note`.
An omitted explicit `firsttimestep` also produces `config_unsupported` under v1.
Keep the original file and explicitly select `mania prepare-native` when the
original fresh full-system NAMD 3.0.3 inputs, initialization PDB and associated
log and chemistry evidence are available. For a duplicate, empty or malformed
field, consult the original configuration at the reported location.

```text
structure coordinates parameters paraTypeCharmm cwd outputname dcdfile
firsttimestep numsteps timestep dcdfreq seed outputenergies restartfreq
binaryoutput restartname binaryrestart DCDUnitCell
exclude oneFourScaling 1-4scaling cutoff switching switchdist pairlistdist
stepspercycle PME PMETolerance PMEGridSpacing fullElectFrequency nonbondedFreq
GPUresident rigidBonds
cellBasisVector1 cellBasisVector2 cellBasisVector3 cellOrigin wrapAll temperature
langevin langevinDamping langevinTemp langevinHydrogen useGroupPressure
useFlexibleCell useConstantArea langevinPiston langevinPistonTarget
langevinPistonPeriod langevinPistonDecay langevinPistonTemp
```

For an omitted `firsttimestep`, the 3.0.3 default of zero needs agreement from the versioned log, first write, DCD header and full write sequence. The raw DCD timestep must equal the NAMD AKMA value rounded once to binary32. The scientific clock uses decimal step × timestep in fs ÷ 1,000 for ps. In this example file index 0 is step 50,000 at 100 ps. Index 999 is step 50,000,000 at 100,000 ps. Production lasts 100 ns and the saved span is 99.9 ns. [NAMD 3.0.3 timestep parameters](https://www.ks.uiuc.edu/Research/namd/current/ug/node37.html) · [Configuration base and ordered parameters](https://www.ks.uiuc.edu/Research/namd/current/ug/node12.html)

`clock.initial_step_origin` in `readiness.json` distinguishes an explicit step
from the corroborated default. A null `clock` in a full draft leaves physical
time unresolved. Use the role and line information to recover the complete
matching log and original DCD, including its closure and each write. File
index zero has the time of the first observed write.

Discovery reads directory entries and configuration text. Bounded preflight and dry-run read metadata, check control digests and sizes, and inspect topology selections. They defer full source hashing and coordinate verification. Preparation, explicit revalidation, runtime attachment and native result validation reopen the sources. A later same-length change can pass bounded preflight and fail full verification. The text limits are 1 MiB per configuration, 512 MiB per log, 16 KiB per configuration or log line, and 80 MiB per native JSON evidence record. Exceeding a limit blocks verification. Every admitted DCD frame is checked. No coordinates are transformed by preparation.

[Русский](../rus/namd-inspection.md#native-preparation)

<a id="synthetic"></a>
## Reproduce the synthetic example

Start at the root of the source revision installed with `md`. Use the public frame-only generator in its subset mode to create a fresh diagnostic workspace. The parent has six atoms and eleven frames. Its external derivative has four atoms in parent order `[2, 0, 1, 5]` and uses parent frames 1 through 9 inclusive. The generator also supplies the matching derivative PSF, both controls and the force-field definitions used below. [Generator](../../examples/prepare_frame_only_fixture.py)

```sh
export MANIA_SOURCE="$PWD"
case_root=$(mktemp -d)
python -I -B - "$MANIA_SOURCE/examples/prepare_frame_only_fixture.py" "$case_root/diagnostic" <<'PY'
import runpy
import sys

prepare_fixture = runpy.run_path(sys.argv[1])["prepare_fixture"]
prepare_fixture(sys.argv[2], subset=True)
PY
cd "$case_root/diagnostic"
mania inspect --engine namd --psf raw/original.psf --dcd prepared/derivative.dcd \
  --selection all --method contacts --method lipid_contacts --format json
```

The parent PSF and exported DCD are both readable. The JSON reports six PSF atoms, four coordinate slots, `run_readiness: blocked` and `atom_count_mismatch`. The process exits 0. Read the readiness and issues before deciding what evidence to recover. A matching selection count would still leave atom order to prove. Repeat `--selection` or `--method` for each requested item. The default methods are contacts and static RIN.

The ordinary command returns **0** for a readable pair, including a count mismatch or invalid supplied authority, and **2** when either input cannot be inspected completely. With `--preflight`, a blocking input or requested method returns **3**. Cancellation returns **130**. Read the report’s `outcome`, `run_readiness`, issue codes, roles, reasons and next actions. `requires_preflight` means the input checks can be taken to the configured native preflight. Status and observations carry the same meaning in text and `mania.input_inspection.v1` JSON. Inspection creates no run directory. To read a saved JSON report, use `read_input_inspection(path)` from `mania.preprocessing.namd_runtime`. It checks the integer exit code against the outcome and checks verification and readiness claims against the recorded observations. Re-inspect the sources to check their current state.

The ordinary reader samples up to the first five and the final DCD frame. Empty remarks and one-frame files can be diagnosed. Header fields, sampled reader times and reader spacing are diagnostic. A nonfinite DCD time step appears as `null` at `raw_header.delta`. The report retains readable counts and identifies the field in its issues. Native time requires the validated `--time-control` and its actual configuration, log and bound DCD. `--namd-config`, `--namd-log` and repeatable `--segment` can help diagnose missing or unsupported evidence. Matching original config, log, PSF and native header can establish coordinate order independently while the clock remains unknown. Nested control sources must be inside the trusted workspace. Use `--source-root` for another workspace or name the exact original native config and log. Use configured segment verification for clocks assembled from source runs. A periodic flag alone leaves PBC suitability unverified.

<a id="export"></a>
## Preserve the external export

For an external VMD export, start from trusted original NAMD coordinates in PSF order, preserve the actual tool version and keep the original literal configuration and writes log. Use empty `prepared/` and `export/` directories in a **fresh** independent workspace with the original files under `raw/`. This illustrative VMD console recipe selects the two isolated atoms by their source indices and exports every frame. MANIA never runs these commands. The external VMD step was not exercised in the synthetic tests. The tests independently generated and re-read actual PSF/DCD bytes. [VMD atom selection](https://www.ks.uiuc.edu/Research/vmd/vmd-1.9.4/ug/node123.html) · [VMD trajectory export](https://www.ks.uiuc.edu/Research/vmd/vmd-1.9.4/ug/node122.html)

```tcl
set m [mol new raw/original.psf type psf waitfor all]
mol addfile raw/original.dcd type dcd waitfor all molid $m
set a [atomselect $m {index 0 2}]
set slots [$a get index]
set last [expr {[molinfo $m get numframes] - 1}]
set frames {}
for {set i 0} {$i <= $last} {incr i} {lappend frames $i}
$a writepsf prepared/derivative.psf
animate write dcd prepared/derivative.dcd beg 0 end $last skip 1 waitfor all sel $a $m
set f [open export/map.json {WRONLY CREAT EXCL}]
puts $f [format {[%s]} [join $slots ,]]
close $f
set f [open export/export.json {WRONLY CREAT EXCL}]
puts $f [format {{"tool":"VMD","version":"%s","operation":"ordered_dcd_extraction","transformation":"none","ordered_parent_indices":[%s],"source_frames":[%s]}} [vmdinfo version] [join $slots ,] [join $frames ,]]
close $f
$a delete
```

Array position is the zero-based local slot. Record the ordered indices **returned by the exporter** and the actual source frame for every DCD frame. For an intentional permutation, use an exporter that preserves the requested order and records it. Keep exact tool/version, settings and original map with the export. An edited approval or matching names, atom counts and hashes alone cannot establish the slot order.

<a id="verify"></a>
## Verify topology and the actual coordinate slots

The following Python examples run in the synthetic workspace. The first call hashes the bound sources and streams the explicit extraction. Only a successful verification publishes the create-only `mania.namd_derived_topology.v1` record. Reopening checks paths, sizes, text identities, map and topology. Full verification additionally rehashes the DCDs and replays every recorded frame.

```python
from pathlib import Path
from mania.preprocessing.namd_derived import (
    prepare_derived_topology, read_derived_topology, verify_derived_topology,
)

record = Path("order/rechecked.json")
created = prepare_derived_topology(
    record, parent_psf=Path("raw/original.psf"), parent_dcd=Path("raw/original.dcd"),
    derived_psf=Path("prepared/derivative.psf"), derived_dcd=Path("prepared/derivative.dcd"),
    atom_map=Path("export/map.json"), export=Path("export/export.json"),
    config=Path("raw/original.conf"), log=Path("raw/original.log"),
)
assert read_derived_topology(record) == created
verified = verify_derived_topology(
    record, derived_psf=Path("prepared/derivative.psf"), derived_dcd=Path("prepared/derivative.dcd")
)
print(verified.procedure.ordered_parent_indices, verified.procedure.source_frames)
```

The supported parent route uses one original, native DCD with a corroborating filename/creator header, supported literal config and matching writes log. The first DCD title must give the exact configured filename in `FILENAME=<name> CREATED BY NAMD`, optionally prefixed with `REMARKS `. The standard date/user title and empty padding are accepted. Additional export or creator claims leave order unverified. The original source PSF and DCD must be the ones named by the config. Source paths are checked inside the workspace for this evidence record. The default workspace is the record directory’s parent. Use the same explicit `source_root` when binding and checking files in another authorized source workspace. Use separate input and evidence directories. A missing, changed or contradictory source requires recovery of the original evidence or a fresh verified export.

Both PSFs are read independently. The validator checks consecutive original serials on each side, segment, residue identifiers including insertion codes, residue membership, atom names, exact types, charges, masses and induced topology. The local serial is local index + 1 and the original parent serial is parent index + 1. Supported material sections include bonds, angles, dihedrals, impropers, donor/acceptor pairs, explicit exclusions and cross terms. Unsupported material sections, lost residue identities and covalent cuts block verification. For example, a nonempty unvalidated group or lone-pair section blocks admission. Retain the original material topology when re-exporting.

The coordinate comparison supports pure, untransformed three-dimensional float32 DCD XYZ positions with no fixed atoms. It checks every slot bit-for-bit against its recorded parent atom, rejecting nonfinite data and ambiguity with any parent slot. Source frames must be unique, increasing and cover the entire target. Unit-cell, wrapping, fitting, interpolation, independent restart lineage and scientific time are outside this XYZ proof. A failed or interrupted comparison cannot publish a verified record.

<a id="elements"></a>
## Establish elements for the loaded PSF

The existing `mania.namd_atom_type_elements.v1` binds to the loaded derivative, its exact type counts, all supported force-field sources and their definitions. Type keys are case sensitive. Explicit element tokens are case insensitive. Supported elements are H, C, N, O, P, S, Na and Cl. Supported inventory suffixes are `.rtf`, `.prm`, `.str` and `.crd`. Declare required inputs explicitly. A required `.inp` blocks coverage. Keep the parent control with the parent. Publish element controls to a dedicated evidence directory. When reopening, an explicitly supplied source directory anchors the inventory. Otherwise the control directory, or its parent for a PSF in a sibling directory, bounds nested sources. For another authorized location pass `source_root` explicitly.

```python
from pathlib import Path
from mania.preprocessing.namd_authority import inspect_chemistry, prepare_element_control

psf = Path("prepared/derivative.psf")
control = Path("elements/rechecked.json")
coverage = inspect_chemistry(psf, Path("toppar"), required_sources=("synthetic.rtf",))
print([(t.atom_type, t.count, t.status, t.element) for t in coverage.types])
prepare_element_control(psf, Path("toppar"), control, required_sources=("synthetic.rtf",))
assert inspect_chemistry(psf, element_control=control).verified
```

All matching MASS records participate. One consistent explicit element establishes a direct assignment even if other records omit a token. Conflicting, malformed, missing, unsupported or stale evidence blocks acceptance. Only an exact type with definitions that **all** omit an element token may receive a separately reviewed assignment. This synthetic tokenless example produces an unresolved draft with a source role, identity, size, SHA-256, line number and exact text.

```python
import json
from pathlib import Path
from mania.preprocessing.namd_authority import inspect_chemistry

directory = Path("review/toppar")
directory.mkdir(parents=True)
with (directory / "synthetic.str").open("x") as stream:
    stream.write("MASS -1 C 12.011\nMASS -1 O 15.999 O\n")
candidate = inspect_chemistry(Path("prepared/derivative.psf"), directory)
with Path("review/drafts.json").open("x") as stream:
    json.dump([d.model_dump(mode="json") for d in candidate.drafts], stream, indent=2)
assert not candidate.verified
```

For an independent review use the v1 JSON array of `ReviewedAssignment` records. Each accepted row supplies `atom_type`, `element`, `status: accepted`, a `rationale` containing more than whitespace, and `evidence` citing the exact definition. Copy the complete source, line and text objects from the draft. The draft’s `source_role` belongs outside a v1 assignment. Supply `review/accepted.json` only after a reviewer has provided the decision. In its absence the type stays unresolved. This command consumes that separate file.

```python
from pathlib import Path
from mania.preprocessing.namd_authority import inspect_chemistry, prepare_element_control

psf = Path("prepared/derivative.psf")
control = Path("elements/reviewed.json")
prepare_element_control(psf, Path("review/toppar"), control, reviews=Path("review/accepted.json"))
assert inspect_chemistry(psf, element_control=control).verified
```

<a id="readiness"></a>
## Read the evidence together


```sh
mania inspect --engine namd --psf prepared/derivative.psf --dcd prepared/derivative.dcd \
  --derived-record order/rechecked.json --element-control elements/rechecked.json \
  --verify-derived --method contacts --format text
```


```python
from pathlib import Path
from mania.preprocessing.namd_runtime import inspect_inputs

report = inspect_inputs(
    engine="namd", psf=Path("prepared/derivative.psf"), dcd=Path("prepared/derivative.dcd"),
    derived_record=Path("order/rechecked.json"), element_control=Path("elements/rechecked.json"),
    methods=("contacts",), verify_derived=True,
)
print(report.topology.status, report.coordinate_order.status, report.chemistry.status)
print(report.physical_time.status, report.pbc.status, report.run_readiness)
```

The verified synthetic pair reports topology, coordinate order and chemistry as `verified`. Physical time is `unknown`, PBC is `unverified`, and run readiness is `blocked`. Local frame references identify the extraction only. Omitting `--verify-derived` defers the full coordinate check. Header times do not establish a scientific clock. Native NAMD coordinate runs still require both existing controls. Use configured v2 preflight for derived execution.

If the report contains `atom_count_mismatch`, recover a PSF for the actual DCD. For `derived_stale`, recover the bound original bytes or prepare a fresh record for the new inputs. For `derived_inconsistent`, check the ordered export against the original frames and atom map. Recomputing a digest cannot correct a slot mismatch. For `physical_time_unknown`, retain the unknown clock until source-backed native time evidence applies.

<a id="frame-only"></a>
## Analyze a verified export by file frame

Start in this checkout with its regular wheel and MDAnalysis installed. The preparation command creates a new workspace containing a five-atom, eight-frame synthetic fixture, its original and exported coordinates, force-field text, ordered map, controls and full runnable YAML. It refuses an existing destination. The two PSF/DCD pairs have identical coordinates and different header clocks. The export includes a separate oxygen site for the environment SASA variant. [Complete configuration](../../examples/frame-only.yaml)

```sh
export MANIA_SOURCE="$PWD"
case_root=$(mktemp -d)
python -I -B "$MANIA_SOURCE/examples/prepare_frame_only_fixture.py" "$case_root/frame-case"
cd "$case_root/frame-case"
mania inspect --config frame-only.yaml --preflight --format json
mania run --config frame-only.yaml --dry-run --format json
mania run --config frame-only.yaml
mania artifacts validate --root results-frame-only
```

Use `mania.run_config.v2`, root `mode: exploratory`, and `namd_input.time.kind: frame_only` with a nonblank declaration. Set `derived_topology_path`, `elements_path` and the PBC declaration on the same system. The dry-run checks source paths, topology, chemistry, selections and the frame request. It defers comparing every XYZ slot to execution. The run repeats admission against the loaded PSF/DCD and records the result under the requested output root. A stale input or an unsupported clock request fails. Standalone inspection keeps its native readiness semantics.

Contacts and static RIN are the defaults. The example explicitly requests typed contacts, centrality through static RIN, communities, ordinal temporal RIN, fingerprints, PCA, clustering, Rg, fitted RMSD, RMSF and both SASA variants. SASA measures global positions 0, 2, 4 and 6. Remove the environment variant and its settings for a protein-only export. RMSF needs at least two observed samples. Physical windows, durations, mapped Cα RMSD and lipid/glycan window workflows require a verified clock. Static comparison needs compatible bindings, protocol and frame populations. Enrichment needs supplied reference, mapping and annotations. QC, replay, profiles and replica aggregation retain their source requirements. This single-input example supplies no comparison member, region annotations, reviewed QC evidence, physical replay plan or profile manifests.

Each verified input has one `preprocessing/frame_evidence.json`. It binds the composite identity, source digests, selected file and parent frame indices, protocols, method outcomes and observation row counts. Parent frames identify coordinate lineage. Scientific times, deltas and spacing are null in JSON or blank in CSV. `time_spacing_status` is `unavailable`. Elapsed run time remains a wall-clock measurement. A SASA sample position refers to its position in the global request before applying the method stride.

Frame-only contacts retain their per-frame CSV, including when ordinary retention is off. A completed empty middle frame in a three-frame window gives a typed pair present in the two outer frames frequency 2/3 and fingerprint values 1, 0, 1. A failed or cancelled middle observation withholds the full-window frequency and projection. A legacy sparse table with just the two accepted rows retains 2/2. Interrupted runs retain completed contact rows and their failure history. Aggregate measurements require their own completed calculations.

A technically valid result can report failure or cancellation. Read the run status and methods as well as the integrity result. `SCIENTIFIC_VALIDATION_NOT_PERFORMED`, applicable `PBC_UNVERIFIED` and `authoritative_release_eligible=false` follow the outputs on readback. The fixture establishes technical behavior only.

<a id="verified-segments"></a>
## Analyze one export from verified NAMD segments

This tutorial uses an installed regular Core wheel with the MDAnalysis extra. Start in the checkout. The generator creates six synthetic coordinate writes across two linked NAMD invocations. Its export keeps five frames and permutes the atom slots. The workspace holds the original PSF, both DCDs, configurations, logs, restart files, external derivative, export recipe, ordered atom map and the element control for the loaded PSF. Each preparation command creates a new record in a separate directory.

Pass one `--segment ID CONFIG LOG DCD` per original invocation, starting with the predecessor. Relative file operands, including `--output`, resolve from `--source-root`. Use fresh destinations for both records. `prepare-segments` verifies actual writes, predecessor checkpoints and successor inputs. `prepare-order` reopens that lineage, the original coordinates and both PSFs to verify the atom map and the frame-by-frame extraction against the runtime DCD. Supply the matching derivative PSF from the external export. Neither command creates a PSF or repairs a trajectory. [Generator](../../examples/prepare_verified_segments_fixture.py) · [Configuration](../../examples/verified-segments.yaml)

```sh
set -eu
export MANIA_SOURCE="$PWD"
MANIA_PY=$(command -v python)
case_root=$(mktemp -d)
"$MANIA_PY" -I -B "$MANIA_SOURCE/examples/prepare_verified_segments_fixture.py" "$case_root/segments" --originals-only
cd "$case_root/segments"
"$MANIA_PY" -I -B -m mania prepare-segments --source-root . --parent-psf raw/original.psf \
  --derived-psf prepared/derivative.psf --derived-dcd prepared/derivative.dcd \
  --atom-map export/map.json --export export/export.json --output lineage/segments.json \
  --segment first raw/first.conf raw/first.log raw/first.dcd \
  --segment second raw/second.conf raw/second.log raw/second.dcd
"$MANIA_PY" -I -B -m mania prepare-order --source-root . --lineage lineage/segments.json --output order/derived.json
"$MANIA_PY" -I -B -m mania inspect --config verified-segments.yaml --preflight --format json
"$MANIA_PY" -I -B -m mania run --config verified-segments.yaml --dry-run
if [ "${FULL_INSPECTION:-0}" = 1 ]; then
  "$MANIA_PY" -I -B -m mania inspect --config verified-segments.yaml --verify-derived --format json
fi
"$MANIA_PY" -I -B -m mania run --config verified-segments.yaml
"$MANIA_PY" -I -B -m mania artifacts validate --root results-segments
```

The configured preflight and dry-run check the bounded source evidence and the requested population. Set `FULL_INSPECTION=1` to check all source hashes and every export slot before execution. Runtime verifies the actual open DCD and reuses a proof only for an unchanged binding. A failed clock request needs a separate, independently eligible frame-only configuration.

The generator copies the complete configuration below into the new workspace. To select the first three file frames, replace the entire `physical_time` block in the system entry with `frames: {indexes: [0, 1, 2]}` and remove `physical_windows: {}` from `methods`. The `physical_windows` method requires `physical_time.windows`. Keep `namd_input.time.kind` set to `verified_segments` and choose a fresh `output.root`. In this example the three selected frames retain their verified times of 10, 20 and 30 ps.

```yaml
schema_version: mania.run_config.v2
project: synthetic-segments
mode: exploratory
systems:
  - id: protein
    trajectory_id: exported
    replica_id: r1
    condition: synthetic
    variant_id: synthetic-control
    engine: namd
    topology: prepared/derivative.psf
    trajectories: [prepared/derivative.dcd]
    namd_input:
      derived_topology_path: order/derived.json
      elements_path: elements/control.json
      time:
        kind: verified_segments
        lineage_path: lineage/segments.json
    pbc:
      mode: unverified
      declaration: "Physical PBC suitability has not been established for this export."
    physical_time:
      production_start_ns: 0.01
      production_end_ns: 0.06
      frame_stride_ps: 10.0
      windows:
        length_ns: 0.02
        step_ns: 0.02
        overlap_percent: 0.0
        boundary_profile: mania.window_boundaries.inclusive.v1
methods:
  contacts: {selection: protein}
  rg: {selection: protein}
  physical_windows: {}
output:
  root: results-segments
  retain_perframe: true
```

### Source evidence and clock

The supported single-file coordinate output follows NAMD 3.0/3.0.1. Supply the executable version banner from the original log. Configuration operands may use plain literal tokens, a preceding literal `set name value`, `$name` or `${name}`. Declare `structure`, `timestep` in fs, `dcdfreq`, `firsttimestep`, a literal `dcdfile` or `outputname`, followed by ordered positive `run N` or `run norepeat N` commands. An output prefix supplies the default `.dcd` suffix. Full comment lines and `;#` comments are supported. Simple inline `#` comments are supported on pre-run NAMD option lines. Literal settings such as `coordinates`, `parameters`, `cutoff`, `temperature` and cell vectors have explicit admission rules. Unrecognized commands, control flow, substitutions requiring evaluation, redefinitions and changes to the integration timestep are rejected. Referenced scripts are never executed. [NAMD configuration and run commands](https://www.ks.uiuc.edu/Research/namd/3.0.1/ug/node9.html) · [NAMD input and output](https://www.ks.uiuc.edu/Research/namd/3.0.1/ug/node12.html)

The log must identify the PSF, named DCD, integration timestep, DCD frequency and first write. The first possible write is the next global frequency multiple strictly after the initial step. Ordered run messages, actual coordinate-write entries, parent DCD title and binary header, and the reported completion boundary must agree. Initialization can report zero steps. Verification records the original file identities, line numbers and zero-based write ordinals. A continuation requires a completed, identified checkpoint at the preceding last write, its corresponding binary coordinates and velocities, and the successor's actual checkpoint inputs and writes. Periodic continuation also needs its applicable extended-system checkpoint. An interrupted prefix requires the evidenced successor. File counts and a planned continuation cannot supply missing records. The supported untransformed checkpoint comparison requires exact agreement in the parent DCD's float32 XYZ representation. [NAMD initialization and first-write reporting](https://www.ks.uiuc.edu/Research/namd/doxygen/SimParameters_8C_source.html) · [Coordinate and restart writes](https://www.ks.uiuc.edu/Research/namd/doxygen/Output_8C_source.html)

A JSON array supplies the ordered, zero-based atom indices. The separate export record uses `tool`, `version`, `operation: "ordered_dcd_extraction"`, `transformation: "none"`, `ordered_parent_indices` and `source_frames`. Each source frame has exactly `segment_id` and `parent_frame`. Array order defines the local DCD order. The lineage binds these files, both PSFs, the derivative DCD and each source segment. The v2 topology record binds the lineage digest. Verification re-reads both PSFs and compares every local XYZ slot with the same parent frame and atom. Each local frame requires a unique ordered source write, even if the request selects one frame. A coordinate transformation needs a different, independently supported procedure.

On the admitted axis `time_ps = Decimal(step) * Decimal(timestep_fs) / 1000`. The tutorial's file frames 0 through 4 have exact times 10, 20, 30, 50 and 60 ps. The raw reader reports about 1 ps spacing and empty remarks. The physical grid requests 40 ps at ordinal 3 and records `requested_time_not_observed`. The inclusive 10–30 ps window contains three completed observations and a contact in two, yielding 2/3. The 30–50 ps window has two observed samples of three requested. Its source-table occupancy is measured over the two resolved frames. The full requested-population frequency is withheld. SASA stride applies to positions on the original request, including missing positions. Independent input identities retain separate records and populations.

The parser refuses oversized evidence explicitly. It supports up to 256 source segments, 100,000 actual writes in total, 100,000 local frame references, 16 KiB per line, 1 MiB per configuration, 512 MiB of logs in total and 80 MiB per lineage, map or export JSON record. The raw inputs remain read-only. Externally prepared PBC, partner coordinates, variant identity, raw/prepared sources and mapped references each have separate method prerequisites. Generic fitted RMSD takes explicit ordered selections. The legacy mapped Cα reopen does not support this derived policy. Physical time grants no PBC or scientific qualification.

For `pbc.mode: prepared`, the independent raw clock and chemistry must describe the very same original NAMD config, log, PSF and DCD. The current native v1 raw-clock grammar rejects the ordered `run` required by the verified-segment grammar. These interfaces therefore cannot currently establish prepared PBC for this derived policy. An identical copy at another path or a separately written literal config cannot supply that evidence.

### Fresh starts, continuations and relocated originals

When only the full-system PSF and an exported DCD are available, set `MANIA_PY`, `PARENT_PSF` and `DCD` to absolute paths for the approved Python and the two diagnostic inputs. Run `"$MANIA_PY" -I -B -m mania inspect --engine namd --psf "$PARENT_PSF" --dcd "$DCD" --selection protein --format json`. Read `run_readiness`, both counts and the issue codes even on exit 0. A six-atom PSF and four-slot DCD returned `blocked` with `atom_count_mismatch`. Stop there until the actual matching derivative PSF, parent coordinate files, atom/frame extraction evidence and loaded-PSF chemistry are available. A readable report or equal atom counts cannot authorize a run.

When original coordinates, logs or checkpoint files are missing, record which source and segment you can verify. A continuation plan establishes neither the occurrence of a write nor the order of exported frames. Keep unproved steps and times unassigned. Recover the original evidence for each independent input before requesting a verified clock. Identify the writer from the original invocation and headers. The supported banners are NAMD 3.0 and 3.0.1.

A fresh step-zero production may read a PDB, `bincoordinates` and `extendedSystem`, specify `temperature` and `seed`, and issue one corroborated `reinitvels` before the runs. Preserve the actual initial artifacts and original log. Each declared coordinate PDB needs the file identity from the supported fresh initialization. A successor that declares a PDB must refer to that same file. A declaration outside this representation blocks verification. The XSC can carry a prior cell-state step. Scientific time starts at the explicitly established production step zero. A continuation instead needs the predecessor's completed checkpoint, matching binary coordinates and velocities, applicable XSC, a matching global start, different output and actual successor writes. Within one invocation DCD writes, restart records and final output must agree in step order. Distinct events can share a step. A reported final velocity must agree with the final step and precede program termination, even when the coordinate DCD has already closed. A supported XSC has one labeled data row with a step, complete basis vectors and origin, and finite values in every admitted column. Its presence does not qualify PBC. The bounded grammar admits the documented literal pressure/thermostat, scaling and GPU directives, repeated `parameters`, and sequential runs such as settling followed by production. Supply the actual force-field inventory separately for chemistry. Ambiguous executable text alongside a comment, duplicate or unbound logged authority, contradictory writes and fatal evidence block the verified policy. [NAMD configuration and `reinitvels`](https://www.ks.uiuc.edu/Research/namd/3.0.1/ug/node9.html) · [NAMD extended-system files](https://www.ks.uiuc.edu/Research/namd/3.0.1/ug/node35.html)

When originals contain absolute names from another host, add `--relocation export/relocation.json` to `prepare-segments`. The Python equivalent is `prepare_segment_lineage(..., relocation=path)`. Supply the original names and unmodified files inside the trusted `--source-root`. For example, the following map resolves `/archive/originals/segment-a/run.dcd` to `raw/segment-a/run.dcd` under that root.

```json
{
  "schema_version": "mania.namd_source_relocation.v1",
  "directories": [{"original": "/archive/originals", "local": "raw"}]
}
```

A map takes 1–256 disjoint directory pairs. The original directory is absolute POSIX and the local directory is workspace-relative (`.` can designate the root). Every foreign absolute authority name needs an explicit mapping. For relative operands preserve the original config directory relationship. The verifier checks the original config and log spellings before resolving local sources, and binds the map and all scientific source identities. Traversal, symlinks, conflicting or ambiguous identities and changed sources fail. The supported writer stores exact 80-byte ASCII title records. A relocated source or a truncated first title requires both writer records, including the supported date/user record. Complete unrelocated legacy titles retain their existing handling. A long name can lose its suffix in the first title. Accepting that title requires exact writer bytes together with corroborating full-name, original-source and coordinate evidence. Bounded preflight and dry-run precede optional full inspection. Preparation and mandatory runtime verification can read all parent frames even for a short request. The supported original banner must be observed in each log. [NAMD coordinate output](https://www.ks.uiuc.edu/Research/namd/doxygen/Output_8C_source.html) · [NAMD DCD writer](https://www.ks.uiuc.edu/Research/namd/doxygen/dcdlib_8C_source.html)

An inclusive 0.01–0.03 ns interval admits one 0.02 ns window. The 0.04–0.06 ns interval also admits one such window, with the absent 40 ps sample explicitly missing. Protein windows require `contacts.selection: protein`. RMSF with `first_selected` needs the first requested frame and at least two observed frames. The SASA stride must leave an observed requested ordinal. Configured inspection and planning check these prerequisites before full coordinate proof. On readback, completed empty contact frames and missing points must agree across the contact and temporal records. A per-frame completion marker is published only after its payloads reach the owned output. On overwrite, failure of the first metadata replacement preserves the previous result, including that marker. After the effective configuration and run plan reach the owned root, the old marker is retired before any payload it covers changes. New mixed v0.4 native sampling is checked against its native control and genuine execution evidence.


### Migration and results

The segment path reads `mania.namd_segment_lineage.v1` and uses `mania.namd_segment_lineage.v2` for relocated sources or bound fresh initialization. The remaining records are `mania.namd_derived_topology.v2`, `mania.input_inspection.v2` for configured inspection, `mania.run_plan.v3`, `mania.frame_evidence.v2`, `mania.run_provenance.v0.4`, `mania.run_summary.v4` and `mania.runtime_metadata.v0.3`. Inventory stays at v0.1 with a compulsory digest for frame evidence under either checksum policy. Native v1 and explicit frame-only configurations continue to use their existing contracts. In a mixed v2 run with a physical selector, v0.4 provenance preserves the input's `requested.physical_time` including units and windows. Historical v0.3 reports keep the selector and spacing originally recorded. A result-file publication failure retains the original error, published measurements and computed observation counts. Check the method status and inventory to determine which tables are available. The release flag stays false, with `SCIENTIFIC_VALIDATION_NOT_PERFORMED` and applicable `PBC_UNVERIFIED` throughout.

[Guide home](README.md) · [Русский](../rus/namd-inspection.md)
