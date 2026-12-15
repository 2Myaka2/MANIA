"""Create-only, reviewable proposals and explicit local-frame decisions."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from mania.output_paths import (
    protected_product_roots,
    publish_new_evidence,
    require_bounded_authority_file,
    validate_output_root,
)
from mania.preprocessing.namd_authority import _unique_pairs, source_identity
from mania.preprocessing.namd_derived import _states, _unchanged
from mania.preprocessing.namd_diagnostic import _inputs, read_diagnostic
from mania.preprocessing.namd_native_sources import digest
from mania.preprocessing.namd_reconstruction import (
    attachment_paths,
    compare_review,
    contact_domain,
    projection,
    retained_review,
    review_view,
    scope,
    verify,
)
from mania.run_config import (
    Frames,
    ReviewedReconstruction,
    RunConfig,
    RunPreflightError,
    _path,
)
from mania.run_config_io import _bind
from mania.run_plan import _input_statuses

Data = dict[str, Any]


def prepare(
    *,
    request: Path,
    record: Path,
    candidate: str,
    replica: str,
    methods: Data,
    root: Path,
    output: Path,
    review: Path | None = None,
    frames: Data | None = None,
    reference: Path | None = None,
    mapping: Path | None = None,
    reviewer: str | None = None,
    decision: str | None = None,
    pbc: str | None = None,
    accepts_uncertain_order: bool = False,
) -> Data:
    """Create an inert review or acknowledge its scope after full verification."""
    if type(accepts_uncertain_order) is not bool:
        raise ValueError("Explicit Boolean acknowledgement required")
    if accepts_uncertain_order:
        if not (review and reviewer and decision and pbc):
            raise ValueError(
                "Require retained review, reviewer, decision and PBC declaration"
            )
    elif any(x is not None for x in (review, reviewer, decision, pbc)):
        raise ValueError("Decisions require explicit acceptance of uncertain order")

    request, record = _path(request).absolute(), _path(record).absolute()
    _, paths, initial = _inputs(request, record)
    diagnostic = read_diagnostic(record)
    e = diagnostic["evidence"]
    c, f, _, issues = projection(e, replica, candidate)
    if source_identity(request).model_dump() != e["sources"].get("request"):
        raise ValueError("Supply the independently retained request used for scanning")

    scan = source_identity(record).model_dump()
    review_path = _path(review).absolute() if review else None
    if review_path is not None:
        require_bounded_authority_file(review_path, (paths["dcd/" + replica],))
        paths["review"] = review_path
    rec = dict(
        kind="conditional_reconstruction",
        request=request,
        record=record,
        review=(
            source_identity(review_path).model_dump()
            if review_path is not None
            else dict(path=output.absolute(), size_bytes=1, sha256="0" * 64)
        ),
        candidate=candidate,
        representation="raw_xyz",
        decision=decision or "pending",
        reviewer=reviewer or "pending",
        accepts_uncertain_order=True,
        domain_sha256="0" * 64,
        attachments_sha256="0" * 64,
        sources_sha256=digest(e["sources"]),
        record_sha256=scan["sha256"],
        diagnostic_sha256=diagnostic["sha256"],
        map_sha256=c["map_sha256"],
        topology_sha256=c["topology_sha256"],
        profile_sha256=e["profile_sha256"],
        available_frames=f["shape"][0],
        hypothesis_sha256="0" * 64,
    )
    selector = frames if frames is not None else {"indexes": f["requested"]}
    invalid_selector = None
    try:
        frame_options = Frames.model_validate(selector)
    except ValidationError as exc:
        # Keep the actual invalid selector in the inert view. A placeholder
        # satisfies the shared config model for the other scoped options.
        invalid_selector = selector
        frame_options = Frames()
        if accepts_uncertain_order:
            raise RunPreflightError(
                "Supply an increasing execution selector and review it again"
            ) from exc
    system = dict(
        id="projection",
        trajectory_id="export",
        replica_id=replica,
        engine="namd",
        topology=paths["psf"],
        trajectories=[paths["dcd/" + replica]],
        pbc=dict(mode="unverified", declaration=pbc or "pending"),
        frames=frame_options,
        reconstruction=rec,
    )
    if reference is not None:
        system["reference"] = dict(reference_path=_path(reference).absolute())
    if mapping is not None:
        system["mapping_path"] = _path(mapping).absolute()
    payload = dict(
        schema_version="mania.run_config.v6",
        project="conditional",
        mode="exploratory",
        systems=[system],
        methods=methods,
        output=dict(root=_path(root).absolute(), retain_perframe=True),
    )
    config = RunConfig.model_validate(payload)
    payload["methods"] = _bind(config.methods, Path.cwd())
    config = RunConfig.model_validate(payload)
    attachments = attachment_paths(config, proposed_config=output.absolute())
    paths.update({f"attachment/{i}": p for i, p in enumerate(attachments)})
    states = _states(paths)
    if any(states[role] != before for role, before in initial.items()):
        raise RunPreflightError("Source changed during review preparation")
    attachment_ids = [source_identity(p).model_dump() for p in attachments]
    if attachments and attachments != attachment_paths(
        config, proposed_config=output.absolute()
    ):
        raise RunPreflightError("Attachment sources changed during review preparation")
    rec["attachments_sha256"] = digest(attachment_ids)
    if not issues:
        try:
            rec["domain_sha256"] = digest(contact_domain(config, c))
        except RunPreflightError:
            # Show the planner's blocker in the inert review.
            pass
    rec["hypothesis_sha256"] = scope(RunConfig.model_validate(payload))
    config = RunConfig.model_validate(payload)
    view = review_view(
        config, diagnostic, scan, attachment_ids, invalid_selector=invalid_selector
    )
    verified = None
    if review_path is not None:
        chosen = config.systems[0].reconstruction
        assert isinstance(chosen, ReviewedReconstruction)
        compare_review(retained_review(chosen), view)
        validate_output_root(
            config.output.root,
            inputs=(*paths.values(), output.absolute()),
            protected_roots=protected_product_roots(),
        )
        verified = verify(
            config,
            _input_statuses(config, config.systems[0]),
            proposed_config=output.absolute(),
        )
        verified.universe.trajectory.close()
        view = config.model_dump(mode="json", exclude_unset=True)

    def check_sources() -> None:
        _unchanged(paths, states)
        if verified is not None:
            verified.check()

    text = (
        yaml.safe_dump(view, sort_keys=False, allow_unicode=True)
        if accepts_uncertain_order
        else json.dumps(view, allow_nan=False, indent=2) + "\n"
    )
    if review_path is None and len(text.encode("utf-8")) > 16 << 20:
        raise RunPreflightError("Reconstruction review exceeds the bounded JSON limit")
    publish_new_evidence(
        output, text, inputs=tuple(paths.values()), before_publish=check_sources
    )
    return view


def add_parser(commands: Any) -> None:
    from mania.preprocessing.namd_diagnostic_cli import _Once

    p = commands.add_parser(
        "reconstruct",
        allow_abbrev=False,
        help="Review a projected export or acknowledge conditional use",
    )
    p.add_argument("action", choices=("review", "acknowledge"))
    for name in ("request", "record", "root", "output"):
        p.add_argument("--" + name, type=Path, required=True, action=_Once)
    for name in ("reference", "mapping", "review"):
        p.add_argument("--" + name, type=Path, action=_Once)
    for name in ("candidate", "replica", "methods"):
        p.add_argument("--" + name, required=True, action=_Once)
    for name in ("frames", "reviewer", "decision", "pbc"):
        p.add_argument("--" + name, action=_Once)
    p.add_argument("--accept-uncertain-order", action=_Once, nargs=0, default=None)


def command(args: argparse.Namespace) -> int:
    args.accept_uncertain_order = args.accept_uncertain_order is not None
    if (args.action == "acknowledge") != args.accept_uncertain_order:
        print("Acknowledgement requires --accept-uncertain-order", file=sys.stderr)
        return 2
    try:
        options = vars(args).copy()
        for key in ("action", "command"):
            del options[key]
        options["accepts_uncertain_order"] = options.pop("accept_uncertain_order")
        for key in ("methods", "frames"):
            if options[key] is not None:
                options[key] = json.loads(options[key], object_pairs_hook=_unique_pairs)
                if type(options[key]) is not dict:
                    raise ValueError("Expected a JSON options object")
        view = prepare(**options)
        print(json.dumps(view, indent=2, allow_nan=False))
        return 0
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"MANIA BLOCKED: {exc}", file=sys.stderr)
        return (
            3
            if isinstance(exc, RunPreflightError)
            else 4
            if isinstance(exc, OSError)
            else 2
        )
