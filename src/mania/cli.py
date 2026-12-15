"""Unified execution and explicit technical artifact diagnostics."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mania.scientific_qualification import ScientificQualificationV1

from mania._version import __version__


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mania",
        description=(
            "MANIA scientific workflows with explicit configuration and "
            "source authority."
        ),
    )
    parser.add_argument("--version", action="version", version=f"mania {__version__}")
    commands = parser.add_subparsers(dest="command")
    from mania.preprocessing.namd_diagnostic_cli import add_diagnostic_parser
    from mania.preprocessing.namd_native_prepare import add_parser as add_native_parser
    from mania.preprocessing.namd_reconstruction_cli import (
        add_parser as add_reconstruction,
    )

    add_reconstruction(commands)
    add_native_parser(commands)
    add_diagnostic_parser(commands)
    run_parser = commands.add_parser(
        "run", help="Execute a configured scientific workflow"
    )
    run_parser.add_argument("--config", required=True)
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print a bounded read-only plan",
    )
    run_parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Dry-run presentation; json preserves the complete run plan",
    )
    inspection = commands.add_parser(
        "inspect", help="Inspect NAMD input evidence without starting a run"
    )
    inspection.add_argument(
        "--config",
        type=Path,
        help="Inspect a prepared native or verified derived run configuration",
    )
    inspection.add_argument("--engine", choices=("namd",))
    inspection.add_argument("--psf", type=Path, help="PSF to inspect")
    inspection.add_argument("--dcd", type=Path, help="DCD to inspect")
    inspection.add_argument(
        "--selection",
        action="append",
        default=[],
        help="Candidate PSF selection to count (repeatable)",
    )
    inspection.add_argument(
        "--method",
        action="append",
        default=[],
        help="Run-config method name to assess (repeatable)",
    )
    inspection.add_argument(
        "--element-control", type=Path, help="Loaded-PSF v1 control"
    )
    inspection.add_argument("--toppar", type=Path, help="Force-field source directory")
    inspection.add_argument(
        "--required-source",
        action="append",
        type=Path,
        default=[],
        help="Declared source in the force-field inventory",
    )
    inspection.add_argument("--reviews", type=Path, help="Separate element reviews")
    inspection.add_argument("--time-control", type=Path, help="Native v1 time control")
    inspection.add_argument("--namd-config", type=Path, help="Original NAMD config")
    inspection.add_argument("--namd-log", type=Path, help="Original NAMD log")
    inspection.add_argument(
        "--segment",
        type=Path,
        action="append",
        default=[],
        help="Additional segment evidence to diagnose",
    )
    inspection.add_argument(
        "--derived-record", type=Path, help="Evidence for this external derivative"
    )
    inspection.add_argument(
        "--source-root",
        type=Path,
        help="Trusted workspace for nested evidence files",
    )
    inspection.add_argument(
        "--verify-derived",
        action="store_true",
        help="Explicitly hash and replay the entire bound extraction",
    )
    inspection.add_argument("--format", choices=("text", "json"), default="text")
    inspection.add_argument(
        "--preflight",
        action="store_true",
        help="Return 3 if a requested input prerequisite is blocked",
    )
    segments = commands.add_parser(
        "prepare-segments",
        help="Verify original NAMD writes and create their source lineage",
    )
    for option in (
        "source-root",
        "parent-psf",
        "derived-psf",
        "derived-dcd",
        "atom-map",
        "export",
        "output",
    ):
        segments.add_argument("--" + option, type=Path, required=True)
    segments.add_argument(
        "--relocation",
        type=Path,
        action="append",
        help="Closed original-to-local directory map inside the trusted source root",
    )
    segments.add_argument(
        "--segment",
        action="append",
        nargs=4,
        required=True,
        metavar=("ID", "CONFIG", "LOG", "DCD"),
        help="One original segment in execution order",
    )
    order = commands.add_parser(
        "prepare-order",
        help="Verify PSFs, atom map and all coordinate slots against a segment lineage",
    )
    for option in ("source-root", "lineage", "output"):
        order.add_argument("--" + option, type=Path, required=True)
    artifacts = commands.add_parser(
        "artifacts", help="Technical artifact integrity diagnostics"
    )
    diagnostics = artifacts.add_subparsers(dest="diagnostic", required=True)
    validation = diagnostics.add_parser(
        "validate", help="Validate an explicit existing MANIA result directory"
    )
    validation.add_argument("--root", required=True)
    args = parser.parse_args(argv)
    if args.command == "reconstruct":
        from mania.preprocessing.namd_reconstruction_cli import command as reconstruct

        return reconstruct(args)
    if args.command == "diagnose-export":
        from mania.preprocessing.namd_diagnostic_cli import diagnostic_command

        return diagnostic_command(args)
    if args.command == "prepare-native":
        from mania.preprocessing.namd_native_prepare import command

        return command(args)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "run" and args.format == "json" and not args.dry_run:
        parser.error("--format json requires --dry-run")
    if args.command in ("prepare-segments", "prepare-order"):
        from mania.run_config import _path

        root = Path(args.source_root).absolute()
        try:

            def bound(path: str | Path) -> Path:
                return root / _path(path)

            if args.command == "prepare-segments":
                from mania.preprocessing.namd_segments import (
                    SegmentInput,
                    prepare_segment_lineage,
                )

                if args.relocation and len(args.relocation) != 1:
                    raise ValueError(
                        "Supply exactly one relocation map when relocating sources"
                    )
                prepare_segment_lineage(
                    output=bound(args.output),
                    source_root=root,
                    parent_psf=bound(args.parent_psf),
                    derived_psf=bound(args.derived_psf),
                    derived_dcd=bound(args.derived_dcd),
                    atom_map=bound(args.atom_map),
                    export=bound(args.export),
                    relocation=bound(args.relocation[0]) if args.relocation else None,
                    segments=tuple(
                        SegmentInput(label, bound(conf), bound(log), bound(dcd))
                        for label, conf, log, dcd in args.segment
                    ),
                )
            else:
                from mania.preprocessing.namd_derived import prepare_segmented_topology

                prepare_segmented_topology(
                    bound(args.output),
                    lineage_path=bound(args.lineage),
                    source_root=root,
                )
        except KeyboardInterrupt:
            return 130
        except (ValueError, OSError, RuntimeError) as exc:
            print(f"MANIA BLOCKED: {exc}", file=sys.stderr)
            return 3
        print(f"Prepared {bound(args.output)}")
        return 0
    if args.command == "inspect":
        from mania.cli_presentation import format_inspection
        from mania.preprocessing.namd_runtime import InputInspection, inspect_inputs

        if args.config is not None:
            from mania.cli_presentation import format_plan
            from mania.preprocessing.namd_runtime import inspect_configured_inputs

            raw_options = (
                args.engine,
                args.psf,
                args.dcd,
                args.selection,
                args.method,
                args.element_control,
                args.toppar,
                args.required_source,
                args.reviews,
                args.time_control,
                args.namd_config,
                args.namd_log,
                args.segment,
                args.derived_record,
                args.source_root,
            )
            if any(raw_options):
                parser.error(
                    "--config and individual source roles are mutually exclusive"
                )
            report = inspect_configured_inputs(
                args.config, verify_derived=args.verify_derived
            )
            if args.format == "json":
                print(report.model_dump_json(indent=2))
            else:
                print(
                    f"Configured inspection ({report.verification}): {report.outcome}"
                )
                print(
                    format_plan(report.plan)
                    if report.plan is not None
                    else report.diagnostic
                )
            return {"admitted": 0, "blocked": 3, "cancelled": 130}[report.outcome]
        if not (args.engine and args.psf and args.dcd):
            parser.error("Provide --config or all of --engine, --psf and --dcd")
        if args.verify_derived and args.derived_record is None:
            parser.error("--verify-derived requires --derived-record")
        try:
            observation = inspect_inputs(
                engine=args.engine,
                psf=args.psf,
                dcd=args.dcd,
                selections=tuple(args.selection),
                methods=tuple(args.method),
                element_control=args.element_control,
                source_directory=args.toppar,
                required_sources=tuple(args.required_source),
                reviews=args.reviews,
                time_control=args.time_control,
                config=args.namd_config,
                log=args.namd_log,
                segments=tuple(args.segment),
                derived_record=args.derived_record,
                verify_derived=args.verify_derived,
                source_root=args.source_root,
            )
        except KeyboardInterrupt:
            observation = InputInspection.cancelled()
        except ValueError as exc:
            parser.error(str(exc))
        if args.format == "json":
            print(observation.model_dump_json(indent=2))
        else:
            print(format_inspection(observation))
        if observation.exit_code == 130:
            return 130
        if args.preflight and observation.run_readiness == "blocked":
            return 3
        return observation.exit_code
    from mania.cli_presentation import ProgressRenderer, cleanup_warning, format_plan
    from mania.result_readers import ArtifactValidationError, validate_run_artifacts
    from mania.run_config import (
        RunConfigError,
        RunPreflightError,
        _path,
        load_run_config,
    )
    from mania.workflow import (
        RunExecutionError,
        RunMetadataPublicationError,
        build_run_plan,
        run,
    )

    presenter = None
    try:
        if args.command == "artifacts":
            try:
                target = _path(args.root)
            except ValueError as exc:
                raise RunConfigError(str(exc)) from exc
            result = validate_run_artifacts(target)
            if result.summary.mode == "exploratory":
                _warn_exploratory(
                    result.plan.effective_parameters,
                    result.summary.scientific_qualification,
                )
            print(
                f"Technical integrity validated: {result.artifact_count} artifacts; "
                f"run status {result.summary.status}"
            )
            return 0
        config = load_run_config(args.config)
        if args.dry_run:
            plan = build_run_plan(config)
            if args.format == "json":
                if config.mode == "exploratory":
                    _warn_exploratory(config)
                print(
                    json.dumps(
                        plan.to_dict(), ensure_ascii=False, indent=2, allow_nan=False
                    )
                )
            else:
                print(format_plan(plan))
            return 0
        if config.mode == "exploratory":
            _warn_exploratory(config)
        presenter = ProgressRenderer(sys.stderr)
        executed = run(config, progress=presenter)
        if executed.summary.mode == "exploratory":
            _warn_exploratory(
                config, executed.summary.scientific_qualification, inherited_only=True
            )
        print(presenter.finish(executed))
        if executed.cleanup_warning is not None:
            print(cleanup_warning(executed.cleanup_warning), file=sys.stderr)
        return 0
    except RunConfigError as exc:
        print(f"MANIA BLOCKED: {exc}", file=sys.stderr)
        return 2
    except RunPreflightError as exc:
        print(f"MANIA BLOCKED: {exc}", file=sys.stderr)
        return 3
    except ArtifactValidationError as exc:
        print(f"MANIA: {exc}", file=sys.stderr)
        return 4
    except RunMetadataPublicationError as exc:
        print(f"MANIA: {exc}", file=sys.stderr)
        if exc.attempt_id is not None:
            from mania.cli_presentation import discarded_generation

            print(
                discarded_generation(
                    exc.attempt_id, exc.previous, exc.recovery, exc.unverified_paths
                ),
                file=sys.stderr,
            )
        return exc.exit_code
    except RunExecutionError as exc:
        if presenter is not None:
            print(presenter.finish(exc.result, exit_code=exc.exit_code))
        if exc.result.cleanup_warning is not None:
            print(cleanup_warning(exc.result.cleanup_warning), file=sys.stderr)
        if exc.result.summary.mode == "exploratory":
            _warn_exploratory(
                exc.result.plan.effective_parameters,
                exc.result.summary.scientific_qualification,
                inherited_only=True,
            )
        print(
            f"MANIA: {exc}; result status {exc.result.summary.status}", file=sys.stderr
        )
        return exc.exit_code
    except KeyboardInterrupt:
        print("MANIA cancelled before result finalization", file=sys.stderr)
        return 130


def _warn_exploratory(
    config: object,
    qualification: "ScientificQualificationV1 | None" = None,
    *,
    inherited_only: bool = False,
) -> None:
    from mania.cli_presentation import warning_line
    from mania.scientific_qualification import warning_records

    warnings = warning_records(config, qualification)
    if inherited_only:
        warnings = warnings[len(warning_records(config)) :]
    for warning in warnings:
        print(warning_line(warning), file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
