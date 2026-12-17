"""Operator-facing discovery, deliberate review, preparation and revalidation."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import Field, ValidationInfo, field_validator, model_validator

from mania.output_paths import (
    evidence_path,
    publish_new_evidence,
    safe_absolute,
    validate_output_root,
)
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    ChemistryCoverage,
    Digest,
    Element,
    SourceIdentity,
    Text,
)
from mania.preprocessing.namd_derived import _state
from mania.preprocessing.namd_native_control import (
    NATIVE_WARNINGS,
    LiteralWarnings,
    NativeMethod,
    identified_record,
    record,
    reopen,
)
from mania.preprocessing.namd_native_evidence import (
    Assessment,
    Cells,
    Header,
    Population,
    assess,
    chemistry_role,
)
from mania.preprocessing.namd_native_sources import (
    BoundSource,
    Decision,
    FileLink,
    NativeRequest,
    directory,
    discovery,
)
from mania.preprocessing.namd_relocation import DirectoryBinding
from mania.run_config import METHOD_IDS, _path


class ClockSummary(AuthorityModel):
    actual_writes: int
    first_index: Annotated[int, Field(ge=0, le=0)]
    last_index: int
    first_step: int
    last_step: int
    first_ps: str
    last_ps: str
    spacing_ps: str
    duration_ps: str
    saved_span_ps: str
    initial_step_origin: str


_STALE_SOURCES = (
    "A previously bound source changed or is missing. Restore its recorded identity, "
    "supply a fresh --reviewer and --link-evidence for the current sources, "
    "or prepare anew"
)


def _retain_observed_sources(
    baseline: tuple[BoundSource, ...], sources: tuple[BoundSource, ...]
) -> tuple[BoundSource, ...]:
    """Pin each role on first sight, retaining its known identity during outages."""
    retained = {row.role: row for row in sources}
    for old in baseline:
        new = retained.get(old.role)
        # A newly supplied config or log can complete a previously unknown
        # declaration or historical base without replacing any known identity.
        if (
            new is None
            or old.file != new.file
            or any(
                before is not None and before != after
                for before, after in (
                    (old.original, new.original),
                    (old.declaration_line, new.declaration_line),
                    (old.historical_path, new.historical_path),
                )
            )
        ):
            retained[old.role] = old
    return tuple(retained.values())


def _changed_sources(
    baseline: tuple[BoundSource, ...], sources: tuple[BoundSource, ...]
) -> bool:
    return _retain_observed_sources(baseline, sources) != sources


def _attribution(request: NativeRequest) -> tuple[str, str] | None:
    reviewer, evidence = request.reviewer, request.link_evidence
    if reviewer and reviewer.strip() and evidence and evidence.strip():
        return reviewer, evidence
    return None


class SourceConfirmation(AuthorityModel):
    """The mapping decision and the identities present when it was supplied."""

    reviewer: Text
    link_evidence: Text
    sources: Annotated[tuple[BoundSource, ...], Field(min_length=1)]


class Readiness(AuthorityModel):
    schema_version: Literal["mania.namd_native_readiness.v3"]
    status: Literal["blocked", "ready_for_exploratory_preflight"]
    request: NativeRequest
    sources: tuple[BoundSource, ...]
    source_baseline: tuple[BoundSource, ...]
    source_confirmation: SourceConfirmation | None
    verdict_on_historical_bytes: Literal[
        "current identities; historical linkage depends on retained evidence"
    ] = "current identities; historical linkage depends on retained evidence"
    issues: tuple[str, ...]
    native_order: bool
    header: Header | None
    clock: ClockSummary | None
    chemistry: ChemistryCoverage | None
    review_scopes: dict[str, Digest]
    accepted_decisions: tuple[Decision, ...]
    accepted_receipts: tuple[SourceIdentity, ...]
    cells: Cells | None
    composition: dict[str, Population]
    methods: tuple[NativeMethod, ...]
    configured_preflight: int | None
    dry_run: int | None
    warnings: LiteralWarnings = NATIVE_WARNINGS
    authoritative_release_eligible: Literal[False] = False

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_scoped_draft(cls, value: object) -> object:
        if value in (
            "mania.namd_native_readiness.v1",
            "mania.namd_native_readiness.v2",
        ):
            raise ValueError(
                "Earlier readiness drafts lack a separate confirmation scope. "
                "Run a fresh prepare with applicable linkage evidence. "
                "Reuse v2 chemistry receipts with matching sources and citations."
            )
        return value

    @field_validator("authoritative_release_eligible", mode="before")
    @classmethod
    def literal_false(cls, value: object) -> Literal[False]:
        if value is not False:
            raise ValueError(
                "native readiness requires literal false release eligibility"
            )
        return False

    @model_validator(mode="after")
    def check_review_state(self, info: ValidationInfo) -> Readiness:
        if info.mode == "json":
            displayed: list[AuthorityModel] = [self]
            if self.cells:
                displayed.append(self.cells)
            if self.chemistry:
                displayed.extend(self.chemistry.drafts)
                displayed.extend(self.chemistry.issues)
            for row in displayed:
                missing = type(row).model_fields.keys() - row.model_fields_set
                if missing:
                    raise ValueError(f"draft omits displayed fields: {sorted(missing)}")
        confirmation = self.source_confirmation
        scope = confirmation.sources if confirmation else ()
        for rows in (self.sources, self.source_baseline, scope):
            if len({s.role for s in rows}) != len(rows):
                raise ValueError("duplicate source role in readiness")
        attribution = (
            (confirmation.reviewer, confirmation.link_evidence)
            if confirmation
            else None
        )
        if _attribution(self.request) != attribution or _changed_sources(
            scope, self.source_baseline
        ):
            raise ValueError(
                "source confirmation contradicts its attribution or observed identities"
            )
        stale = self.source_baseline != self.sources
        if (
            _retain_observed_sources(self.source_baseline, self.sources)
            != self.source_baseline
            or stale != (_STALE_SOURCES in self.issues)
            or (
                stale
                and (
                    self.native_order
                    or self.configured_preflight is not None
                    or self.dry_run is not None
                )
            )
            or bool(self.issues) != (self.status == "blocked")
        ):
            raise ValueError("readiness contradicts the recorded source baseline")
        types = self.chemistry.types if self.chemistry else ()
        reviewed = {t.atom_type: t.element for t in types if t.status == "reviewed"}
        pending = {t.atom_type for t in types if t.status == "review_required"}
        drafts = self.chemistry.drafts if self.chemistry else ()
        if (
            {d.atom_type for d in drafts} != pending
            or len(drafts) != len(pending)
            or self.review_scopes.keys() != pending | reviewed.keys()
            or {d.atom_type for d in self.accepted_decisions} != reviewed.keys()
            or len(self.accepted_decisions) != len(reviewed)
            or len(self.accepted_receipts) != len(reviewed)
            or len({r.path for r in self.accepted_receipts}) != len(reviewed)
            or any(
                d.element != reviewed[d.atom_type]
                or d.scope_sha256 != self.review_scopes[d.atom_type]
                for d in self.accepted_decisions
            )
        ):
            raise ValueError(
                "draft pending types, reviewed types, scopes and "
                "accepted decisions disagree"
            )
        return self


def _write(path: Path, model: AuthorityModel) -> str:
    raw = (model.model_dump_json(indent=2) + "\n").encode()
    with path.open("xb") as stream:
        stream.write(raw)
    return hashlib.sha256(raw).hexdigest()


def _check_draft_chemistry(report: Readiness) -> tuple[Assessment, bool]:
    """Reopen the ordered local evidence behind the displayed review."""
    receipt_states = {}
    for decision, receipt in zip(
        report.accepted_decisions, report.accepted_receipts, strict=True
    ):
        path = Path(receipt.path)
        receipt_states[path] = _state(path)
        current, identity = identified_record(path, Decision, receipt.sha256)
        if current != decision or identity != receipt:
            raise ValueError(
                "the prior decision differs from its retained review receipt"
            )
    state = assess(report.request, report.accepted_decisions, chemistry_only=True)
    state.states.update(receipt_states)
    state.unchanged()
    previous = tuple(s for s in report.sources if chemistry_role(s.role))
    # Historical base evidence can be missing with the log. Chemical decisions
    # refer to the PSF and the exact local, ordered definition files and tokens.
    # The complete bindings, including the historical base, govern custody below.
    fields = {"role", "declaration_line", "original", "file"}
    if [s.model_dump(include=fields) for s in state.sources] != [
        s.model_dump(include=fields) for s in previous
    ]:
        # A previously missing chemistry source may genuinely have become available.
        return state, report.chemistry is None and not _changed_sources(
            previous, state.sources
        )
    if state.chemistry != report.chemistry or state.scopes != report.review_scopes:
        raise ValueError(
            "draft chemistry, displayed citations or prior decisions "
            "differ from the reopened evidence"
        )
    return state, True


def review(
    draft: Path, target: Path, key: str, element: Element, reviewer: str, rationale: str
) -> Decision:
    before = _state(draft)
    report = record(draft, Readiness)
    if not reviewer.strip() or not rationale.strip():
        raise ValueError("review requires a named reviewer and a nonblank rationale")
    state, matches = _check_draft_chemistry(report)
    state.states[draft] = before
    if not matches:
        raise ValueError(
            "draft PSF or ordered parameter sources changed; prepare a new draft"
        )
    drafts = (
        {d.atom_type: d for d in report.chemistry.drafts} if report.chemistry else {}
    )
    if key not in drafts:
        raise ValueError(f"{key}: no unresolved reviewable definition in this draft")
    decision = Decision(
        schema_version="mania.namd_element_review.v2",
        status="accepted",
        atom_type=key,
        element=element,
        reviewer=reviewer,
        rationale=rationale,
        scope_sha256=report.review_scopes[key],
        evidence=drafts[key].evidence,
    )
    publish_new_evidence(
        target,
        decision.model_dump_json(indent=2) + "\n",
        inputs=(
            draft,
            directory(report.request.directory),
            directory(report.request.parameter_directory),
            *(Path(r.path) for r in report.accepted_receipts),
        ),
        before_publish=state.unchanged,
    )
    return decision


def _config(state: Assessment, manifest_sha: str, results: Path) -> dict[str, Any]:
    req = state.request
    return {
        "schema_version": "mania.run_config.v3",
        "project": req.system,
        "mode": "exploratory",
        "systems": [
            {
                "id": req.system,
                "trajectory_id": "production",
                "replica_id": req.system,
                "engine": "namd",
                "topology": str(state.paths["structure"]),
                "trajectories": [str(state.paths["dcdfile"])],
                "pbc": {
                    "mode": "unverified",
                    "declaration": "Molecular representation is unverified.",
                },
                "namd_authority": {
                    "kind": "native_3_0_3",
                    "bindings_path": "bindings.json",
                    "bindings_sha256": manifest_sha,
                    "elements_path": "elements.json",
                    "time_path": "time.json",
                    "source_directory": req.directory,
                    "parameter_directory": req.parameter_directory,
                },
            }
        ],
        "output": {"root": str(results), "overwrite": False},
    }


def _commands(run_yaml: Path) -> tuple[int, int, tuple[NativeMethod, ...], list[str]]:
    from mania.cli import main
    from mania.preprocessing.namd_runtime import NativeInputInspection
    from mania.run_plan import RunPlan

    codes = []
    issues = []
    plans = []
    for command, option in (("inspect", "--preflight"), ("run", "--dry-run")):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(
                [command, "--config", str(run_yaml), option, "--format", "json"]
            )
        if code == 130:
            raise KeyboardInterrupt
        codes.append(code)
        if code:
            diagnostic = stderr.getvalue().strip()
            if command == "inspect" and stdout.getvalue().strip():
                diagnostic = (
                    json.loads(stdout.getvalue()).get("diagnostic") or diagnostic
                )
            issues.append(f"{command} {option}: {diagnostic}")
        elif command == "inspect":
            plans.append(
                NativeInputInspection.model_validate_json(stdout.getvalue()).plan
            )
        else:
            plans.append(RunPlan.model_validate_json(stdout.getvalue()))
    if plans and any(p != plans[0] for p in plans[1:]):
        issues.append("configured inspection and dry-run produced different plans")
    methods = (
        plans[0].native_preparation.methods
        if plans and plans[0] and plans[0].native_preparation
        else ()
    )
    return codes[0], codes[1], methods, issues


def _report(
    state: Assessment,
    source_baseline: tuple[BoundSource, ...],
    confirmation: SourceConfirmation | None,
    inspect_code: int | None,
    run_code: int | None,
    methods: tuple[NativeMethod, ...],
    receipts: tuple[tuple[Decision, SourceIdentity], ...],
) -> Readiness:
    from mania.run_plan import inspect_method_requirements

    time = state.time
    summary = (
        None
        if time is None
        else ClockSummary(
            actual_writes=len(time.write_steps),
            first_index=0,
            last_index=len(time.write_steps) - 1,
            first_step=time.write_steps[0],
            last_step=time.write_steps[-1],
            first_ps=time.scientific_times_ps[0],
            last_ps=time.scientific_times_ps[-1],
            spacing_ps=time.spacing_ps,
            duration_ps=time.duration_ps,
            saved_span_ps=time.saved_span_ps,
            initial_step_origin=time.firsttimestep_origin,
        )
    )
    if not methods:
        methods = tuple(
            NativeMethod(
                method_id=m.method_id,
                status="blocked",
                reasons=m.blockers,
                prerequisites=m.prerequisites,
                deferred_checks=m.deferred_checks,
            )
            for m in inspect_method_requirements(METHOD_IDS, tuple(state.issues))
        )
    reviewed = (
        {t.atom_type for t in state.chemistry.types if t.status == "reviewed"}
        if state.chemistry
        else set()
    )
    accepted = [(d, r) for d, r in receipts if d.atom_type in reviewed]
    return Readiness(
        schema_version="mania.namd_native_readiness.v3",
        status="blocked" if state.issues else "ready_for_exploratory_preflight",
        request=state.request,
        sources=state.sources,
        source_baseline=source_baseline,
        source_confirmation=confirmation,
        issues=tuple(state.issues),
        native_order=state.order,
        header=state.header,
        clock=summary,
        chemistry=state.chemistry,
        review_scopes=state.scopes,
        accepted_decisions=tuple(d for d, _ in accepted),
        accepted_receipts=tuple(r for _, r in accepted),
        cells=state.cells,
        composition=state.population,
        methods=methods,
        configured_preflight=inspect_code,
        dry_run=run_code,
    )


def text_report(report: Readiness) -> str:
    lines = [
        f"Native NAMD 3.0.3 | {report.status}",
        f"Native order corroborated: {report.native_order}",
        f"Configured preflight: {report.configured_preflight}; "
        f"dry-run: {report.dry_run}",
        " ".join(report.warnings),
        "authoritative_release_eligible=false",
    ]
    if report.clock:
        c = report.clock
        lines.append(f"Initial step origin: {c.initial_step_origin}")
        lines.append(
            f"{c.actual_writes} writes; frames "
            f"0..{c.last_index}; {c.first_ps}..{c.last_ps} ps; "
            f"spacing {c.spacing_ps} ps; duration "
            f"{c.duration_ps} ps; saved span {c.saved_span_ps} ps"
        )
    else:
        lines.append(
            "Physical clock unresolved. Check the configuration and log issues."
        )
    if report.cells:
        lines.append(
            f"Cells: {report.cells.periodic_frames}/{report.cells.frames_read} "
            "periodic records; "
            f"invalid {list(report.cells.invalid)}; ambiguous {report.cells.ambiguous}"
        )
    lines.extend(report.issues)
    if report.chemistry:
        for d in report.chemistry.drafts:
            lines.append(
                f"Review {d.atom_type} "
                f"({report.chemistry.used_type_counts[d.atom_type]} atoms)"
            )
        if report.chemistry.drafts:
            lines.append(
                "See readiness.json for the exact chemistry sources and citations."
            )
    lines.extend(
        f"{k}: {v.atoms} atoms, {v.residues} residues, {v.segments} segments"
        for k, v in report.composition.items()
    )
    lines.extend(
        f"{m.method_id}: {m.status}"
        + (" | " + "; ".join(m.reasons) if m.reasons else "")
        for m in report.methods
    )
    return "\n".join(lines) + "\n"


def prepare(
    request: NativeRequest,
    output: Path,
    results: Path,
    reviews: tuple[Path, ...] = (),
    prior: Readiness | None = None,
    *,
    renew_source_confirmation: bool = False,
) -> Readiness:
    """Publish a complete new generation. An existing generation is never replaced."""
    src = (directory(request.directory), directory(request.parameter_directory))
    previous_receipts = prior.accepted_receipts if prior else ()
    inputs = (*src, *(Path(r.path) for r in previous_receipts), *reviews)
    target = evidence_path(output, inputs=inputs)
    results = safe_absolute(_path(results).absolute())
    validate_output_root(results, inputs=(*inputs, target))
    if os.path.lexists(target):
        raise ValueError("preparation destination exists; choose a fresh generation")
    excluded = {"reviewer", "link_evidence"} if renew_source_confirmation else set()
    if prior and request.model_dump(exclude=excluded) != prior.request.model_dump(
        exclude=excluded
    ):
        raise ValueError(
            "resume requires the original request or explicit linkage renewal"
        )
    attribution = _attribution(request)
    if renew_source_confirmation and attribution is None:
        raise ValueError(
            "a fresh source confirmation requires both --reviewer and --link-evidence"
        )
    receipt_states = {p: _state(p) for p in reviews}
    same_chemistry = True
    if prior:
        checked, same_chemistry = _check_draft_chemistry(prior)
        receipt_states.update(checked.states)
    receipts = (
        *zip(prior.accepted_decisions if prior else (), previous_receipts, strict=True),
        *(identified_record(p, Decision) for p in reviews),
    )
    if not same_chemistry:
        receipts = ()
    state = assess(request, tuple(d for d, _ in receipts))
    state.states.update(receipt_states)
    state.unchanged()
    if not same_chemistry:
        state.issues.append(
            "Draft PSF or ordered parameter sources changed. "
            "Review the current chemistry evidence."
        )
    source_baseline = state.sources
    confirmation = prior.source_confirmation if prior else None
    # A transient alternate config can introduce a role of its own. A complete
    # restoration of the confirmed original roster also restores its declarations.
    restored = (
        confirmation and confirmation.sources == state.sources and not state.issues
    )
    if prior and not restored:
        retained = _retain_observed_sources(prior.source_baseline, state.sources)
        missing_roles = {s.role for s in retained} - {s.role for s in state.sources}
        if retained != state.sources and (
            not renew_source_confirmation or (missing_roles and state.issues)
        ):
            source_baseline = retained
            # An incomplete replacement cannot take over the prior attribution.
            state.request = prior.request
            if renew_source_confirmation:
                state.issues.append(
                    "Linkage renewal deferred because a previously observed source "
                    "is unavailable. "
                    "Restore the required sources and confirm the current mapping."
                )
            state.issues.append(_STALE_SOURCES)
            state.order = False
    if (
        attribution
        and source_baseline == state.sources
        and (prior is None or renew_source_confirmation)
    ):
        if state.sources:
            reviewer, evidence = attribution
            confirmation = SourceConfirmation(
                reviewer=reviewer, link_evidence=evidence, sources=state.sources
            )
        else:
            state.request = request.model_copy(
                update={"reviewer": None, "link_evidence": None}
            )
            state.issues.append(
                "No source identity was available for confirmation. "
                "Supply --reviewer and --link-evidence with the current sources."
            )
    inspect_code = run_code = None
    methods: tuple[NativeMethod, ...] = ()
    # The lock also protects an empty target against concurrent cooperating publishers.
    lock = evidence_path(
        target.with_name("." + target.name + ".prepare-lock"), inputs=src
    )
    lock.mkdir(mode=0o700)
    try:
        if os.path.lexists(target):
            raise ValueError("preparation destination exists")
        with tempfile.TemporaryDirectory(prefix=".native-", dir=target.parent) as temp:
            bundle = Path(temp) / "bundle"
            bundle.mkdir(mode=0o700)
            if not state.issues:
                assert state.elements and state.time
                etag = _write(bundle / "elements.json", state.elements)
                ttag = _write(bundle / "time.json", state.time)
                btag = _write(bundle / "bindings.json", state.bindings(ttag, etag))
                run_yaml = bundle / "RUN.yaml"
                run_yaml.write_text(
                    yaml.safe_dump(_config(state, btag, results), sort_keys=False),
                    encoding="utf-8",
                )
                inspect_code, run_code, methods, issues = _commands(run_yaml)
                state.issues.extend(issues)
                if issues:
                    for p in bundle.iterdir():
                        p.unlink()
            report = _report(
                state,
                source_baseline,
                confirmation,
                inspect_code,
                run_code,
                methods,
                receipts,
            )
            _write(bundle / "readiness.json", report)
            (bundle / "readiness.txt").write_text(text_report(report), encoding="utf-8")
            state.unchanged()
            evidence_path(target, inputs=inputs)
            if os.path.lexists(target):
                raise ValueError("preparation destination appeared during verification")
            bundle.rename(target)
    finally:
        lock.rmdir()
    return report


def add_parser(commands: Any) -> None:
    parser = commands.add_parser(
        "prepare-native", help="Prepare or revalidate one full-system NAMD 3.0.3 input"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("discover", "prepare"):
        p = actions.add_parser(
            action,
            help="List local candidates"
            if action == "discover"
            else "Scan all sources and publish a new generation",
        )
        p.add_argument("--system", required=True)
        p.add_argument(
            "--inputs", type=Path, required=True, help="One local run directory"
        )
        p.add_argument(
            "--parameters", type=Path, required=True, help="Local parameter directory"
        )
        p.add_argument("--config-file")
        p.add_argument("--log-file")
        p.add_argument(
            "--original-config",
            help="Historical absolute name, used only for lexical comparison",
        )
        p.add_argument(
            "--bind",
            nargs=3,
            action="append",
            default=[],
            metavar=("ROLE", "ORIGINAL", "LOCAL"),
        )
        p.add_argument(
            "--directory-bind",
            nargs=2,
            action="append",
            default=[],
            metavar=("ORIGINAL_DIRECTORY", "LOCAL_DIRECTORY"),
        )
        p.add_argument(
            "--component",
            nargs=2,
            action="append",
            default=[],
            metavar=("CATEGORY", "SELECTION"),
        )
        if action == "prepare":
            p.add_argument("--review", type=Path, action="append", default=[])
            p.add_argument("--reviewer")
            p.add_argument("--link-evidence")
            p.add_argument("--output", type=Path, required=True)
            p.add_argument("--results", type=Path, required=True)
    p = actions.add_parser(
        "review", help="Accept one supported unresolved chemical assignment"
    )
    for option in ("draft", "output"):
        p.add_argument("--" + option, type=Path, required=True)
    for option in ("type", "element", "reviewer", "rationale"):
        p.add_argument("--" + option, required=True)
    p = actions.add_parser(
        "resume",
        help="Repeat full preparation from one draft with scoped review receipts",
    )
    p.add_argument("--draft", type=Path, required=True)
    p.add_argument("--review", type=Path, action="append", default=[])
    p.add_argument("--reviewer")
    p.add_argument("--link-evidence")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--results", type=Path, required=True)
    p = actions.add_parser(
        "revalidate", help="Reopen all source bytes and repeat native semantic checks"
    )
    p.add_argument("--config", type=Path, required=True)


def command(args: argparse.Namespace) -> int:
    import sys

    try:
        if args.action == "revalidate":
            from mania.run_config_io import read_bound_run_config

            # Revalidation remains possible after a user has separately run the YAML.
            config = read_bound_run_config(args.config.absolute())
            if config.schema_version != "mania.run_config.v3":
                raise ValueError("revalidate requires a native v3 configuration")
            _, _, times = reopen(config.systems[0], full=True)
            print(
                json.dumps(
                    {
                        "verification": "full",
                        "frames": len(times.write_steps),
                        "PBC_UNVERIFIED": True,
                        "SCIENTIFIC_VALIDATION_NOT_PERFORMED": True,
                        "authoritative_release_eligible": False,
                    }
                )
            )
            return 0
        if args.action == "review":
            value = review(
                args.draft.absolute(),
                args.output.absolute(),
                args.type,
                args.element,
                args.reviewer,
                args.rationale,
            )
            print(value.model_dump_json(indent=2))
            return 0
        prior = None
        renew_source_confirmation = False
        if args.action == "resume":
            prior = record(args.draft.absolute(), Readiness)
            request = prior.request
            if args.reviewer is not None or args.link_evidence is not None:
                renew_source_confirmation = True
                request = request.model_copy(
                    update={
                        "reviewer": args.reviewer,
                        "link_evidence": args.link_evidence,
                    }
                )
        else:
            if len(dict(args.component)) != len(args.component):
                raise ValueError("duplicate component selection")
            request = NativeRequest(
                system=args.system,
                directory=str(args.inputs.absolute()),
                parameter_directory=str(args.parameters.absolute()),
                original_config=args.original_config,
                config_file=args.config_file,
                log_file=args.log_file,
                components=dict(args.component),
                directories=tuple(
                    DirectoryBinding(original=o, local=p)
                    for o, p in args.directory_bind
                ),
                bindings=tuple(
                    FileLink(role=k, original=o, local=p) for k, o, p in args.bind
                ),
                reviewer=getattr(args, "reviewer", None),
                link_evidence=getattr(args, "link_evidence", None),
            )
        if args.action == "discover":
            paths, decls, issues = discovery(request)
            print(
                json.dumps(
                    {
                        "verification": "discovery_only",
                        "system": request.system,
                        "candidates": {k: str(v) for k, v in paths.items()},
                        "declarations": [d.model_dump() for d in decls],
                        "issues": issues,
                        "requires_full_preparation": True,
                    },
                    indent=2,
                )
            )
            return 0
        report = prepare(
            request,
            args.output,
            args.results,
            tuple(p.absolute() for p in args.review),
            prior,
            renew_source_confirmation=renew_source_confirmation,
        )
        print(text_report(report), end="")
        return 3 if report.issues else 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        print(f"MANIA BLOCKED: {exc}", file=sys.stderr)
        return 4 if args.action == "revalidate" else 3
