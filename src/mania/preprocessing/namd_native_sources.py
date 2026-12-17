"""Scoped local source discovery and relocation for native 3.0.3 evidence."""

from __future__ import annotations

import hashlib
import json
import os
from collections import defaultdict
from pathlib import Path
from typing import Literal

from pydantic import Field

from mania.output_paths import (
    require_bounded_authority_file,
    require_input_file,
    require_input_files,
    safe_absolute,
)
from mania.preprocessing.namd_authority import (
    AuthorityModel,
    Digest,
    SourceIdentity,
    SourceRecord,
    Text,
)
from mania.preprocessing.namd_native_config import (
    _FILES,
    AmbiguousHistoricalPath,
    Declaration,
    Invocation,
    _inspect_declarations,
    configuration_cwd,
    decimal_literal,
    historical_path,
)
from mania.preprocessing.namd_relocation import (
    DirectoryBinding,
    RelocatedDirectories,
    SourceRelocation,
)
from mania.run_config import _path


class FileLink(AuthorityModel):
    role: Literal["structure", "coordinates", "dcdfile", "parameters"]
    original: Text
    local: Text


class NativeRequest(AuthorityModel):
    system: Text
    directory: Text
    parameter_directory: Text
    original_config: str | None = None
    config_file: str | None = None
    log_file: str | None = None
    bindings: tuple[FileLink, ...] = ()
    directories: tuple[DirectoryBinding, ...] = ()
    components: dict[str, str] = {}
    reviewer: str | None = None
    link_evidence: str | None = None


class Decision(AuthorityModel):
    schema_version: Literal["mania.namd_element_review.v2"]
    status: Literal["accepted"]
    atom_type: Text
    scope_sha256: Digest
    evidence: tuple[SourceRecord, ...] = Field(min_length=1)
    element: Literal["H", "C", "N", "O", "P", "S", "Na", "Cl"]
    reviewer: Text
    rationale: Text


class BoundSource(AuthorityModel):
    role: str
    declaration_line: int | None
    original: str | None
    historical_path: str | None
    file: SourceIdentity


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


class _SourceIssue(ValueError):
    """A bounded diagnostic about a rejected local source candidate."""


def directory(value: str) -> Path:
    try:
        root = _path(value)
        if root.is_absolute() and root != root.parent and safe_absolute(root).is_dir():
            return root
    except (ValueError, OSError):
        pass
    raise _SourceIssue("supply a safe, accessible local directory below the root")


def member(root: Path, token: str) -> Path:
    try:
        path = root / _path(token)
    except ValueError:
        raise _SourceIssue(
            "source requires a literal local name without traversal"
        ) from None
    if not path.is_relative_to(root):
        raise _SourceIssue("file is outside its assigned source directory")
    try:
        return require_input_file(path)
    except (ValueError, OSError) as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            reason = "missing source file; restore the original or supply a --bind"
        elif isinstance(exc, OSError) or isinstance(exc.__cause__, OSError):
            reason = "inaccessible source file; check its permissions and availability"
        else:
            reason = "source must be a safe regular file within the selected directory"
        raise _SourceIssue(reason) from None


def _one(root: Path, explicit: str | None, suffixes: set[str], role: str) -> Path:
    if explicit:
        return member(root, explicit)
    found = sorted(p for p in root.iterdir() if p.suffix.lower() in suffixes)
    if len(found) != 1:
        reason = "ambiguous candidates" if found else "missing source file"
        raise _SourceIssue(f"{reason}; supply the original with --{role}-file")
    return member(root, str(found[0]))


def metadata_paths(request: NativeRequest) -> tuple[dict[str, Path], list[str]]:
    root = directory(request.directory)
    paths: dict[str, Path] = {}
    errors: list[str] = []
    for role, explicit, suffixes in (
        ("config", request.config_file, {".conf", ".namd"}),
        ("log", request.log_file, {".log", ".out"}),
    ):
        try:
            candidate = _one(root, explicit, suffixes, role)
            require_bounded_authority_file(candidate)
            paths[role] = candidate
        except _SourceIssue as exc:
            errors.append(f"{role}: {exc}")
        except ValueError:
            errors.append(f"{role}: supply a separate regular text evidence file")
        except OSError:
            errors.append(
                f"{role}: inaccessible source; check permissions and location"
            )
    if len(paths) == 2:
        try:
            if len(require_input_files(tuple(paths.values()))) != 2:
                raise ValueError("config and log alias")
        except (ValueError, OSError):
            errors.append("config/log: supply separate accessible metadata sources")
            paths.clear()
    return paths, errors


def discovery(
    request: NativeRequest,
) -> tuple[dict[str, Path], tuple[Declaration, ...], list[str]]:
    paths, errors = metadata_paths(request)
    original = None
    if request.original_config:
        try:
            original = historical_path(request.original_config)
        except AmbiguousHistoricalPath as exc:
            errors.append(str(exc))
    return resolve_sources(request, paths, errors, original)


def declared_sources(
    decls: tuple[Declaration, ...], base: Path, *, partial: bool = False
) -> dict[str, tuple[Declaration, Path]]:
    """Keep ordered occurrences and resolve names lexically, without opening them."""
    result = {}
    previous_line = 0
    for d in decls:
        if d.line <= previous_line or not d.tokens:
            raise ValueError("invalid native declaration order or missing token")
        previous_line = d.line
        if d.key not in _FILES:
            continue
        try:
            operand = d.file_operand()
        except AmbiguousHistoricalPath:
            if partial:  # inspect_declarations already recorded the rejected line.
                continue
            raise
        if d.key in {"structure", "coordinates", "dcdfile", "parameters"}:
            role = f"parameters:{d.line}" if d.key == "parameters" else d.key
            if role in result:
                raise ValueError(f"{role}: ambiguous native source declaration")
            result[role] = d, base / operand
    return result


def binding_conflicts(
    historical: dict[str, Path | None], paths: dict[str, Path]
) -> dict[str, str]:
    by_name: dict[Path, set[tuple[str, Path | None]]] = defaultdict(set)
    by_path: dict[Path, set[tuple[str, Path | None]]] = defaultdict(set)
    inodes: dict[tuple[int, int], set[Path]] = defaultdict(set)
    for local_path in set(paths.values()):
        state = local_path.stat()
        inodes[state.st_dev, state.st_ino].add(local_path)
    aliases = {p for names in inodes.values() if len(names) > 1 for p in names}
    for role, name in historical.items():
        kind = role.partition(":")[0]
        path = paths.get(role)
        if name is not None:
            by_name[name].add((kind, path))
        if path is not None:
            by_path[path].add((kind, name))
    conflicts = {}
    for role, name in historical.items():
        path = paths.get(role)
        if name is not None and len(by_name[name]) > 1:
            conflicts[role] = (
                "conflicting roles or local bindings for a historical name"
            )
        elif path is not None and len(by_path[path]) > 1:
            conflicts[role] = "different historical names or source roles share a file"
        elif path in aliases:
            conflicts[role] = "aliased local sources require distinct files"
    return conflicts


def explicit_files(
    request: NativeRequest,
    declarations: dict[str, tuple[Declaration, Path]],
    base: Path,
    root: Path,
    params: Path,
) -> tuple[dict[str, Path], set[str], list[str]]:
    """Reconcile the operator's lexical names before admitting any occurrence."""
    groups: dict[tuple[str, Path], dict[str, str]] = defaultdict(dict)
    for role, (decl, name) in declarations.items():
        groups[decl.key, name][role] = decl.tokens[0]
    spellings: dict[tuple[str, Path], set[str]] = defaultdict(set)
    destinations: dict[tuple[str, Path], Path] = {}
    invalid: set[str] = set()
    errors = []
    for binding in request.bindings:
        try:
            original = historical_path(binding.original)
        except AmbiguousHistoricalPath as exc:
            errors.append(str(exc))
            continue
        key: tuple[str, Path] = binding.role, base / original
        if key not in groups:
            errors.append(
                f"{binding.role}: unused role-specific file binding; check --bind"
            )
            continue
        try:
            path = member(
                params if binding.role == "parameters" else root, binding.local
            )
            if (
                binding.original in spellings[key]
                or destinations.setdefault(key, path) != path
            ):
                raise _SourceIssue(
                    "duplicate or conflicting role-specific bindings; check --bind"
                )
            spellings[key].add(binding.original)
        except _SourceIssue as exc:
            errors.append(f"{binding.role}: {exc}")
            invalid.update(groups[key])
    overrides = {}
    for key, path in destinations.items():
        occurrences = groups[key]
        named = spellings[key].intersection(occurrences.values())
        for role, token in occurrences.items():
            # Independently resolved repeat spellings still have to agree.
            if token in named or not named:
                overrides[role] = path
    return overrides, invalid, errors


def directory_relocation(
    request: NativeRequest, root: Path, params: Path
) -> RelocatedDirectories | None:
    if not request.directories:
        return None
    common = Path(os.path.commonpath((root, params)))
    mapped = []
    for binding in request.directories:
        historical_path(binding.original)
        local = root / _path(binding.local)
        if not any(local.is_relative_to(r) for r in (root, params)):
            raise ValueError(
                "directory binding outside the supplied input/parameter directories"
            )
        mapped.append(
            DirectoryBinding(
                original=binding.original, local=str(local.relative_to(common))
            )
        )
    return RelocatedDirectories(
        common,
        SourceRelocation(
            schema_version="mania.namd_source_relocation.v1", directories=tuple(mapped)
        ),
    )


def resolve_sources(
    request: NativeRequest,
    paths: dict[str, Path],
    errors: list[str],
    original: Path | None,
) -> tuple[dict[str, Path], tuple[Declaration, ...], list[str]]:
    paths, declarations, errors, _ = _resolve_sources(request, paths, errors, original)
    return paths, declarations, errors


def _resolve_sources(
    request: NativeRequest,
    paths: dict[str, Path],
    errors: list[str],
    original: Path | None,
) -> tuple[dict[str, Path], tuple[Declaration, ...], list[str], bool]:
    root, params = directory(request.directory), directory(request.parameter_directory)
    decls: tuple[Declaration, ...] = ()
    config_usable = False
    try:
        relocation = directory_relocation(request, root, params)
    except AmbiguousHistoricalPath as exc:
        errors.append(str(exc))
        relocation = None
    except (ValueError, OSError):
        raise ValueError(
            "invalid or inaccessible directory relocation; check --directory-bind"
        ) from None
    if "config" in paths:
        try:
            decls, config_issues, config_usable = _inspect_declarations(paths["config"])
            errors.extend(config_issues)
        except ValueError as exc:
            errors.append(str(exc))
        except OSError:
            errors.append("config: inaccessible source; check permissions and location")
    cache: dict[tuple[Path, str], list[Path]] = {}
    try:
        cwd = configuration_cwd(decls)
    except AmbiguousHistoricalPath:
        # Local candidates can still be inspected without claiming an original base.
        cwd, original = Path("."), None
    base = original.parent / cwd if original else cwd
    declarations = declared_sources(decls, base, partial=True)
    overrides, invalid, binding_errors = explicit_files(
        request, declarations, base, root, params
    )
    errors.extend(binding_errors)
    explicit_names = {
        (declarations[role][0].key, declarations[role][1]): path
        for role, path in overrides.items()
    }
    historical: dict[str, Path | None] = {"config": original, "log": None}
    for role, (d, resolved) in declarations.items():
        historical[role] = resolved
        if role in invalid:
            continue
        token = d.tokens[0]
        local_root = params if d.key == "parameters" else root
        try:
            mapped_dir = (
                next(
                    (
                        base
                        for base in relocation.directories
                        if resolved.is_relative_to(base)
                    ),
                    None,
                )
                if relocation
                else None
            )
            if mapped_dir is not None and relocation:
                try:
                    mapped_path = relocation.resolve(str(resolved), paths["config"])
                except ValueError:
                    raise _SourceIssue(
                        "invalid or unsafe relocation; check --directory-bind"
                    ) from None
                if role in overrides and overrides[role] != mapped_path:
                    raise _SourceIssue(
                        "file and directory bindings disagree for this original name"
                    )
                path = member(local_root, str(mapped_path))
            elif role in overrides:
                path = overrides[role]
            else:
                # A relative preserved layout is stronger than a flattened candidate.
                relative = cwd / token
                if original and resolved.is_relative_to(original.parent):
                    relative = resolved.relative_to(original.parent)
                exact = local_root / relative
                if not relative.is_absolute() and exact.is_file():
                    path = member(local_root, str(exact))
                else:
                    name = Path(token).name
                    if (local_root, name) not in cache:
                        cache[local_root, name] = sorted(local_root.rglob(name))
                    matches = cache[local_root, name]
                    same_file = explicit_names.get((d.key, resolved))
                    if len(matches) == 1 and matches[0].parent == local_root:
                        path = member(local_root, str(matches[0]))
                    elif same_file is not None:
                        # The same historical file was explicitly identified under
                        # another spelling. No independent local candidate conflicts.
                        path = same_file
                    elif not matches:
                        raise _SourceIssue(
                            "missing source file; restore the original or use --bind"
                        )
                    elif len(matches) > 1:
                        raise _SourceIssue(
                            f"ambiguous: {len(matches)} candidates; identify the "
                            "original with --bind"
                        )
                    else:
                        raise _SourceIssue(
                            "only a basename match outside the declared "
                            "layout; confirm a specific --bind"
                        )
            if d.key == "coordinates" and path.suffix.lower() == ".coor":
                raise _SourceIssue(
                    "unsupported local suffix for initialization coordinates. "
                    "Supply the original initialization PDB or its confirmed binding."
                )
            paths[role] = path
        except _SourceIssue as exc:
            errors.append(f"{role}: {exc}")
        except OSError:
            errors.append(
                f"{role}: inaccessible source; check permissions and location"
            )
    for role, reason in binding_conflicts(historical, paths).items():
        errors.append(f"{role}: {reason}")
        paths.pop(role, None)
    if relocation:
        try:
            relocation.check_used()
        except ValueError as exc:
            errors.append(str(exc))
    for role, suffix in (("structure", ".psf"), ("dcdfile", ".dcd")):
        if role not in paths and not any(d.key == role for d in decls):
            candidates = list(root.glob("*" + suffix))
            if len(candidates) == 1:
                try:
                    paths[role] = member(root, str(candidates[0]))
                except _SourceIssue as exc:
                    errors.append(f"{role}: {exc}")
    try:
        require_input_files(tuple(paths.values()))
        if paths.get("config") is not None and paths.get("config") == paths.get("log"):
            raise ValueError("config and log alias")
    except (OSError, ValueError):
        errors.append("sources: aliased or inaccessible files; supply distinct sources")
    return paths, decls, errors, config_usable


def check_log_sources(
    decls: tuple[Declaration, ...], log: Invocation, base: Path
) -> None:
    if log.source_issues:
        raise ValueError("; ".join(log.source_issues))
    values = {row.key: row.tokens[0] for row in decls}
    aligned = {
        "STRUCTURE FILE": "structure",
        "COORDINATE PDB": "coordinates",
        "DCD FILENAME": "dcdfile",
    }
    for label, key in (
        ("OUTPUT FILENAME", "outputname"),
        ("Reading pdb file", "coordinates"),
    ):
        if label in log.metadata:
            aligned[label] = key
    if "RESTART FILENAME" in log.metadata:
        if "restartfreq" not in values:
            raise ValueError("log RESTART FILENAME without enabled restart output")
        values.setdefault("restartname", values["outputname"] + ".restart")
        aligned["RESTART FILENAME"] = "restartname"
    if "NO RESTART FILE" in log.metadata and (
        "restartfreq" in values or "RESTART FILENAME" in log.metadata
    ):
        line = log.metadata["NO RESTART FILE"][0]
        raise ValueError(
            f"log:{line}: NO RESTART FILE contradicts enabled restart output"
        )
    for label, key in aligned.items():
        if label not in log.metadata:
            raise ValueError(f"log: missing {label}")
        line, observed = log.metadata[label]
        if not observed or base / historical_path(observed) != base / historical_path(
            values[key]
        ):
            raise ValueError(f"log:{line}: {label} does not identify declared {key}")
    target = base / historical_path(values["dcdfile"])
    if any(base / historical_path(name) != target for _, name, _ in log.writes):
        raise ValueError("log coordinate write identifies a different DCD target")
    expected = [base / d.file_operand() for d in decls if d.key == "parameters"]
    if expected != [base / historical_path(name) for name in log.parameters]:
        raise ValueError("ordered parameter declarations differ from the log")
    for label, key in (
        ("RESTART FREQUENCY", "restartfreq"),
        ("RANDOM NUMBER SEED", "seed"),
        ("INITIAL TEMPERATURE", "temperature"),
    ):
        if key in values and label not in log.metadata:
            raise ValueError(f"log: missing configured {label}")
        if label in log.metadata:
            line, observed = log.metadata[label]
            try:
                number, *units = observed.split()
                parsed = decimal_literal(number)
                agrees = (
                    parsed == decimal_literal(values[key])
                    if key in values
                    else key == "seed"
                ) and (
                    not units or key == "temperature" and units in (["K"], ["KELVIN"])
                )
            except ValueError:
                agrees = False
            if not agrees:
                raise ValueError(f"log:{line}: {label} differs from {key}")
