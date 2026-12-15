"""Console adapter for the separate, inert export diagnostic."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from mania.preprocessing.namd_diagnostic import (
    read_diagnostic,
    revalidate,
    review,
    scan,
)
from mania.preprocessing.namd_geometry import Data
from mania.preprocessing.scientific_runtime import PreprocessingOptionalDependencyError
from mania.run_config import RunPreflightError


class _Once(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(self, "repeated argument")
        setattr(namespace, self.dest, values)


def add_diagnostic_parser(commands: Any) -> None:
    parser = commands.add_parser(
        "diagnose-export", help="Diagnose hypothetical DCD slots only"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for action, paths in (
        ("scan", ("request", "output")),
        ("read", ("record",)),
        ("revalidate", ("record", "request")),
        ("review", ("record", "request", "output")),
    ):
        item = actions.add_parser(
            action,
            allow_abbrev=False,
            description="Rebuild the displayed projection from the original request "
            "and issue a new v2 receipt. Rescan and reissue old v1 decisions."
            if action == "review"
            else None,
        )
        for option in paths:
            item.add_argument(
                "--" + option,
                type=Path,
                required=True,
                action=_Once,
                help="Independent original request, used to reopen sources"
                if option == "request"
                else None,
            )
        if action == "review":
            for key in ("candidate", "type", "element", "reviewer", "rationale"):
                item.add_argument("--" + key, required=True, action=_Once)
        item.add_argument("--format", choices=("text", "json"), action=_Once)


def render(data: Data, mode: str) -> str:
    lines = [
        f"{mode} / {data['outcome']} / execution blocked",
        "Order unverified. No parent frame, physical clock or prepared PBC.",
        f"PSF {data['psf'].get('issue', data['psf'].get('atom_count'))}",
        f"Profile {data['profile_sha256']}",
    ]
    for f in data["files"]:
        lines.append(
            f"{f['replica']} {f.get('shape')} {f['coverage']} "
            f"({len(f['frames'])} read) {f.get('failure', '')}"
        )
        for t in f.get("tests", []):
            d = t["decision"]
            lines.append(f"  {t['name']} {d['geometry']} {', '.join(d['blockers'])}")
            if "point" in t:
                lines.append(
                    f"    checkpoint {t['point']['status']}, {t['point']['reason']}"
                )
            for key, examples in t.get("examples", {}).items():
                if examples["contradiction"]:
                    lines.append(f"    {key} {examples['contradiction'][0]}")
        if "draft" in f:
            draft = f["draft"]
            lines.append(
                f"  Chemistry pending {draft['chemistry_pending']}. "
                f"Unresolved alternatives {draft['unresolved_assignments']}"
            )
    lines.append(
        "Verified use needs independent export correspondence. "
        "Resolve selected chemistry and conflicting alternatives separately."
    )
    lines.append(
        f"Repeated groups {len(data['continuity']['repeats'])}. "
        "See JSON for affected slots, warnings, coverage and review needs."
    )
    return "\n".join(lines)


def diagnostic_command(args: argparse.Namespace) -> int:
    mode = {
        "read": "offline",
        "scan": "source scan",
        "revalidate": "sources revalidated",
        "review": "projection review",
    }[args.action]
    try:
        if args.action == "review":
            item = review(
                args.record,
                args.output,
                request=args.request,
                candidate=args.candidate,
                atom_type=args.type,
                element=args.element,
                reviewer=args.reviewer,
                rationale=args.rationale,
            )
            print(item.model_dump_json() if args.format == "json" else mode)
            return 0
        if args.action == "scan":
            result = scan(args.request, args.output)
        elif args.action == "read":
            result = read_diagnostic(args.record)
        else:
            result = revalidate(args.record, args.request)
        data = result["evidence"]
        print(
            json.dumps({"verification": mode, "record": result}, allow_nan=False)
            if args.format == "json"
            else render(data, mode)
        )
        return 4 if data["outcome"] == "incomplete" else 0
    except KeyboardInterrupt:
        code, reason = 130, "cancelled"
    except (PreprocessingOptionalDependencyError, RunPreflightError) as exc:
        code, reason = 3, str(exc)
    except (ValueError, OSError, RuntimeError, RecursionError, OverflowError) as exc:
        code = (
            2
            if args.action in {"scan", "review"} and isinstance(exc, ValueError)
            else 4
        )
        reason = str(exc)
    print(
        json.dumps(
            dict(
                schema_version="mania.export_error.v1",
                code=code,
                reason=reason[:512],
                execution="blocked",
            )
        )
        if args.format == "json"
        else "Execution blocked. " + reason[:512]
    )
    return code
