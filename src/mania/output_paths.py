"""Read-only admission of output paths and deterministic scientific identity tokens."""

from __future__ import annotations

import os
import secrets
import stat
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from contextlib import ExitStack

    from mania.run_config import RunConfig

from mania.canonical_reference import InputIdentity
from mania.run_config import RunPreflightError, _path


@dataclass(frozen=True)
class IdentityPath:
    system_token: str
    trajectory_token: str
    input_identity: InputIdentity

    def to_dict(self) -> dict[str, object]:
        return {
            "system_token": self.system_token,
            "trajectory_token": self.trajectory_token,
            "input_identity": self.input_identity.to_dict(),
        }


def identity_paths(identities: tuple[InputIdentity, ...]) -> tuple[IdentityPath, ...]:
    """Keep first-seen order; never place scientific IDs in filenames."""
    systems: dict[tuple[str, str], str] = {}
    counts: dict[str, int] = {}
    seen: set[tuple[str, str, str, str]] = set()
    result = []
    for identity in identities:
        key = (
            identity.project,
            identity.system_id,
            identity.trajectory_id,
            identity.replica_id,
        )
        if key in seen:
            raise RunPreflightError("Duplicate composite input identity")
        seen.add(key)
        system = (identity.project, identity.system_id)
        if system not in systems:
            systems[system] = f"s{len(systems) + 1:04d}"
        token = systems[system]
        counts[token] = counts.get(token, 0) + 1
        result.append(IdentityPath(token, f"t{counts[token]:04d}", identity))
    return tuple(result)


def safe_absolute(path: Path) -> Path:
    """Reject symlink components before resolution, including dangling links."""
    if not path.is_absolute() or ".." in path.parts:
        raise RunPreflightError("A bound absolute path without traversal is required")
    for part in (*reversed(path.parents), path):
        if part.is_symlink():
            raise RunPreflightError(f"Symlink path component: {part}")
        if part != path and part.exists() and not part.is_dir():
            raise RunPreflightError(f"Parent path is not a directory: {part}")
    return path.resolve(strict=False)


def require_input_file(path: Path) -> Path:
    safe = safe_absolute(path)
    try:
        mode = safe.stat().st_mode
    except OSError as exc:
        raise RunPreflightError(f"Missing required file: {safe}") from exc
    if not stat.S_ISREG(mode):
        raise RunPreflightError(f"Required input is not a regular file: {safe}")
    return safe


def require_input_files(paths: tuple[Path, ...]) -> tuple[Path, ...]:
    """Admit each path, rejecting hard-link aliases of distinct names."""
    inodes: dict[tuple[int, int], Path] = {}
    for path in paths:
        bound = require_input_file(path)
        state = bound.stat()
        key = (state.st_dev, state.st_ino)
        if key in inodes and inodes[key] != bound:
            raise RunPreflightError(f"Aliased input paths: {inodes[key]} and {bound}")
        inodes[key] = bound
    return tuple(inodes.values())


# The supported DCD header starts with a Fortran marker for an 84-byte record.
_DCD_BYTE_ORDER = {b"\x54\x00\x00\x00": "<", b"\x00\x00\x00\x54": ">"}


def _dcd_byte_order(marker: bytes) -> str:
    order = _DCD_BYTE_ORDER.get(marker)
    if order is None:
        raise ValueError("Unsupported DCD record layout")
    return order


def _authority_prefix_kind(prefix: bytes) -> Literal["trajectory", "binary"] | None:
    if prefix[4:8] not in (b"CORD", b"VELD"):
        return "binary" if b"\x00" in prefix else None
    marker = prefix[:4]
    if marker in _DCD_BYTE_ORDER:
        return "trajectory"
    # The signature starts with ASCII, so a preceding UTF-8 character must
    # be complete. Keep text admissible and fail closed on other markers.
    try:
        text = marker.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "binary"
    return None if all(c.isprintable() or c.isspace() for c in text) else "binary"


def require_bounded_authority_file(
    path: Path, trajectories: tuple[Path, ...] = ()
) -> None:
    """Reject trajectory bytes in a planning authority role before any full read."""
    require_input_files((*trajectories, path))
    with path.open("rb") as stream:
        kind = _authority_prefix_kind(stream.read(8))
    if (
        path in trajectories
        or path.suffix.lower() in {".dcd", ".xtc", ".trr"}
        or kind == "trajectory"
    ):
        raise RunPreflightError("A trajectory aliases a bounded scientific authority")
    if kind == "binary":
        raise RunPreflightError(
            "Binary input cannot serve as bounded scientific authority"
        )


def _check_output_location(
    base: Path, inputs: tuple[Path, ...], protected_roots: tuple[Path, ...]
) -> None:
    for source in (
        *inputs,
        *protected_roots,
        *protected_product_roots(),
        *_source_roots(base),
    ):
        bound = safe_absolute(source)
        if base.is_relative_to(bound) or bound.is_relative_to(base):
            raise RunPreflightError(f"Output overlaps input/protected path: {bound}")


def validate_output_root(
    root: Path,
    *,
    inputs: tuple[Path, ...],
    overwrite: bool = False,
    protected_roots: tuple[Path, ...] = (),
) -> tuple[Path, ...]:
    """Admit a root without writes; return only validated prior owned files.

    A later controller must recheck paths and replace only these declared files.
    This check does not delete, create, resume or scientifically approve a run.
    """
    base = safe_absolute(root)
    _check_output_location(base, inputs, protected_roots)
    if not base.exists():
        return ()
    if not base.is_dir():
        raise RunPreflightError("Output root is not a directory")
    contents = tuple(base.iterdir())
    if not contents:
        return ()
    if not overwrite:
        raise RunPreflightError("Output exists; overwrite is false")
    from mania.artifact_inventory_io import read_artifact_inventory, stream_file_sha256
    from mania.run_provenance_io import read_run_provenance

    inventory_path = base / "provenance/artifact_inventory.json"
    provenance_path = base / "provenance/run_provenance.json"
    try:
        inventory = read_artifact_inventory(require_input_file(inventory_path))
        provenance = read_run_provenance(require_input_file(provenance_path))
        if (
            inventory.workflow != "mania.run"
            or provenance.workflow != inventory.workflow
            or provenance.run_id != inventory.run_id
            or inventory.inventory_path != "provenance/artifact_inventory.json"
        ):
            raise ValueError("Ownership run/workflow binding mismatch")
        owned = {inventory_path}
        inode_paths: dict[tuple[int, int], Path] = {}
        for path in (inventory_path, *inputs):
            state = path.stat()
            inode_paths[(state.st_dev, state.st_ino)] = path
        for artifact in inventory.artifacts:
            if artifact.direction != "output":
                continue
            path = require_input_file(base / artifact.path)
            if (
                not path.is_relative_to(base)
                or path.stat().st_size != artifact.byte_size
            ):
                raise ValueError("Owned artifact path/size mismatch")
            if (
                artifact.sha256 is not None
                and stream_file_sha256(path) != artifact.sha256
            ):
                raise ValueError("Owned artifact hash mismatch")
            state = path.stat()
            inode = (state.st_dev, state.st_ino)
            if inode in inode_paths and inode_paths[inode] != path:
                raise ValueError("Owned-output alias collision")
            inode_paths[inode] = path
            owned.add(path)
        if provenance_path not in owned:
            raise ValueError("Provenance is not owned by the inventory")
        actual = set()
        for path in base.rglob("*"):
            safe_absolute(path)
            if path.is_dir():
                if _is_source_checkout(path):
                    raise ValueError("Output contains a protected MANIA source tree")
                continue
            if not stat.S_ISREG(path.stat().st_mode):
                raise ValueError("Output contains a nonregular artifact")
            actual.add(path)
        if actual != owned:
            raise ValueError("Output contains unowned or missing files")
        return tuple(sorted(owned))
    except (OSError, ValueError) as exc:
        raise RunPreflightError(f"Unsafe owned-output overwrite: {exc}") from exc


def _is_source_checkout(root: Path) -> bool:
    """Recognize MANIA source from package metadata and code, never from Git alone."""
    metadata = root / "pyproject.toml"
    code = root / "src/mania"
    if not metadata.is_file() or not all(
        (code / name).is_file() for name in ("__init__.py", "_version.py", "cli.py")
    ):
        return False
    try:
        project = tomllib.loads(metadata.read_text(encoding="utf-8")).get("project")
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise RunPreflightError("Cannot identify potential MANIA source tree") from exc
    return isinstance(project, dict) and project.get("name") == "mania-wania"


def _source_roots(path: Path) -> tuple[Path, ...]:
    return tuple(root for root in (path, *path.parents) if _is_source_checkout(root))


def _additional_protected_roots() -> tuple[Path, ...]:
    value = os.environ.get("MANIA_PROTECTED_ROOTS")
    if value is None:
        return ()
    roots = []
    for entry in value.split(os.pathsep):
        if not entry or any(ord(c) < 32 or ord(c) == 127 for c in entry):
            raise RunPreflightError("Invalid MANIA_PROTECTED_ROOTS directory entry")
        try:
            root = safe_absolute(Path(entry))
            if not root.is_dir():
                raise RunPreflightError(
                    "MANIA_PROTECTED_ROOTS requires existing directories"
                )
        except (OSError, ValueError) as exc:
            raise RunPreflightError("Invalid MANIA_PROTECTED_ROOTS directory") from exc
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def protected_product_roots() -> tuple[Path, ...]:
    """Protect installed code, its verified source tree and declared local roots.

    MANIA_PROTECTED_ROOTS is an optional path-separator-delimited directory list.
    Unrelated archives need an explicit declaration; Git alone is no protection
    signal. Invalid declarations fail admission rather than dropping a guard.
    """
    package = Path(__file__).resolve().parent
    return (package, *_source_roots(package), *_additional_protected_roots())


def evidence_path(path: Path, *, inputs: tuple[Path, ...] = ()) -> Path:
    """Admit an independent preparation record outside product and owned run roots."""
    target = safe_absolute(_path(path).absolute())
    bound = tuple(safe_absolute(_path(item).absolute()) for item in inputs)
    _check_output_location(target, bound, ())
    markers = ("provenance/artifact_inventory.json", "provenance/run_provenance.json")
    if any(
        os.path.lexists(parent / marker)
        for parent in target.parents
        for marker in markers
    ):
        raise RunPreflightError("Evidence path is within a MANIA-owned run directory")
    return target


def publish_new_evidence(
    path: Path,
    text: str,
    *,
    inputs: tuple[Path, ...],
    before_publish: Callable[[], None] | None = None,
) -> None:
    """Publish one complete, create-only evidence file in an existing directory."""
    target = evidence_path(path, inputs=inputs)
    if target.exists():
        raise FileExistsError("Evidence destination already exists")
    directory = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        name = f".mania-{secrets.token_hex(16)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(name, flags, 0o600, dir_fd=directory)
        created = os.fstat(fd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                complete = os.fstat(fd)
                if before_publish is not None:
                    before_publish()
                evidence_path(target, inputs=inputs)
                if not os.path.samestat(target.parent.stat(), os.fstat(directory)):
                    raise RunPreflightError("Evidence output directory changed")
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not os.path.samestat(complete, current) or (
                    complete.st_size,
                    complete.st_mtime_ns,
                    complete.st_ctime_ns,
                ) != (current.st_size, current.st_mtime_ns, current.st_ctime_ns):
                    raise RunPreflightError("Evidence temporary file changed")
                os.link(
                    name,
                    target.name,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                    follow_symlinks=False,
                )
        finally:
            try:
                remaining = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if os.path.samestat(created, remaining):
                    os.unlink(name, dir_fd=directory)
    finally:
        os.close(directory)


@dataclass(frozen=True)
class PriorResult:
    root: Path
    run_id: str


@dataclass(frozen=True)
class ResultCleanupWarning:
    previous: PriorResult
    detail: str
    interrupted: bool = False


@dataclass(frozen=True)
class _DirectoryStamp:
    device: int
    inode: int
    mode: int


def _directory_stamp(path: Path) -> _DirectoryStamp | None:
    try:
        state = safe_absolute(path).lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(state.st_mode):
        raise RunPreflightError(f"Result path is not a directory: {path}")
    return _DirectoryStamp(state.st_dev, state.st_ino, stat.S_IMODE(state.st_mode))


def _file_stamp(path: Path) -> tuple[int, int, int, str]:
    from mania.artifact_inventory_io import stream_file_sha256

    state = path.stat()
    return state.st_dev, state.st_ino, state.st_mtime_ns, stream_file_sha256(path)


@dataclass(frozen=True)
class _DestinationSnapshot:
    directory: _DirectoryStamp | None
    files: dict[Path, tuple[int, int, int, str]]
    run_id: str | None


@dataclass(frozen=True)
class ResultPublication:
    root: Path
    cleanup_warning: ResultCleanupWarning | None = None
    exception: BaseException | None = None
    unverified_prior: Path | None = None


class ResultInstallationError(RuntimeError):
    """The staged generation could not be confirmed as installed."""

    def __init__(
        self,
        detail: str,
        *,
        previous: PriorResult | None = None,
        recovery: PriorResult | None = None,
        interrupted: bool = False,
        unverified_paths: tuple[Path, ...] = (),
    ) -> None:
        super().__init__(detail)
        self.previous = previous
        self.recovery = recovery
        self.interrupted = interrupted
        self.unverified_paths = unverified_paths


class ResultTransaction:
    """Stage an owned run beside its destination and install it as a generation."""

    def __init__(
        self, config: RunConfig, nested: tuple[Path, ...], cleanup: ExitStack
    ) -> None:
        import tempfile

        from mania.run_config_io import _paths

        self.root = safe_absolute(config.output.root)
        self.inputs = (
            tuple(
                p
                for name in type(config).model_fields
                if name != "output"
                for p in _paths(getattr(config, name))
            )
            + nested
        )
        self.overwrite = config.output.overwrite
        self.prior = self.snapshot()
        self.previous = (
            PriorResult(self.root, self.prior.run_id)
            if self.prior.run_id is not None
            else None
        )
        self.root.parent.mkdir(parents=True, exist_ok=True)
        self.work = Path(tempfile.mkdtemp(dir=self.root.parent, prefix=".mania-next-"))
        self.work_stamp = _directory_stamp(self.work)
        self.retain_work = False
        cleanup.callback(self._discard_work)
        self.staged = self.work / "result"
        self.restore_staged_mode: tuple[_DirectoryStamp, int] | None = None
        self.staged_config = config.model_copy(
            update={
                "output": config.output.model_copy(
                    update={"root": self.staged, "overwrite": False}
                )
            }
        )

    def _discard_work(self) -> None:
        import shutil

        if (
            not self.retain_work
            and self.work_stamp is not None
            and _directory_stamp(self.work) == self.work_stamp
        ):
            if self.restore_staged_mode is not None:
                staged, original_mode = self.restore_staged_mode
                if _directory_stamp(self.staged) == staged:
                    os.chmod(self.staged, original_mode, follow_symlinks=False)
            shutil.rmtree(self.work)

    def snapshot(self) -> _DestinationSnapshot:
        from mania.run_provenance_io import read_run_provenance

        directory = _directory_stamp(self.root)
        owned = validate_output_root(
            self.root,
            inputs=self.inputs,
            overwrite=self.overwrite,
            protected_roots=protected_product_roots(),
        )
        files = {path: _file_stamp(path) for path in owned}
        run_id = (
            read_run_provenance(self.root / "provenance/run_provenance.json").run_id
            if files
            else None
        )
        if _directory_stamp(self.root) != directory:
            raise RunPreflightError("Destination changed during inspection")
        return _DestinationSnapshot(directory, files, run_id)

    @staticmethod
    def _generation_at(
        path: Path, directory: _DirectoryStamp | None, run_id: str
    ) -> bool:
        from mania.result_readers import read_run_summary
        from mania.run_provenance_io import read_run_provenance

        try:
            if directory is None or _directory_stamp(path) != directory:
                return False
            owned = validate_output_root(path, inputs=(), overwrite=True)
            return (
                path / "summary.json" in owned
                and read_run_summary(path).run_id == run_id
                and read_run_provenance(path / "provenance/run_provenance.json").run_id
                == run_id
                and _directory_stamp(path) == directory
            )
        except (OSError, ValueError):
            return False

    def publish(
        self, run_id: str, *, before_commit: Callable[[], None] | None = None
    ) -> ResultPublication:
        destination = self.prior.directory
        staged = _directory_stamp(self.staged)
        if staged is None:
            raise RunPreflightError("Staged result directory is missing")
        if destination is not None and staged.mode != destination.mode:
            original_mode = staged.mode
            staged = replace(staged, mode=destination.mode)
            self.restore_staged_mode = staged, original_mode
            os.chmod(self.staged, staged.mode, follow_symlinks=False)
            if _directory_stamp(self.staged) != staged:
                raise RunPreflightError(
                    "Could not establish staged result directory mode"
                )
        if self.snapshot() != self.prior:
            raise RunPreflightError("Destination changed during execution")
        old = self.root.with_name(".mania-prior-" + secrets.token_hex(16))
        if before_commit is not None:
            before_commit()
        if _directory_stamp(self.root) != destination:
            raise RunPreflightError("Destination changed during execution")
        previous = self.previous
        try:
            if previous is not None:
                if os.path.lexists(old):
                    raise OSError("Backup destination is occupied")
                os.rename(self.root, old)
                if os.path.lexists(self.root):
                    raise OSError("Destination is occupied")
            os.rename(self.staged, self.root)
            if _directory_stamp(self.root) != staged:
                raise OSError("Installed result directory changed")
        except BaseException as exc:
            outcome = self._reconcile(run_id, staged, old, exc)
            if not isinstance(exc, (OSError, RunPreflightError, KeyboardInterrupt)):
                raise
            if isinstance(outcome, ResultInstallationError):
                raise outcome from exc
            return outcome
        # The new generation is live. Cleanup can only affect the displaced
        # files and must never turn this commit into an installation failure.
        if previous is not None:
            try:
                self._remove_previous(old)
            except (OSError, RunPreflightError, KeyboardInterrupt) as exc:
                return ResultPublication(
                    self.root,
                    ResultCleanupWarning(
                        PriorResult(old, previous.run_id),
                        str(exc) or "Cleanup interrupted",
                        interrupted=isinstance(exc, KeyboardInterrupt),
                    ),
                )
        return ResultPublication(self.root)

    def _reconcile(
        self, run_id: str, staged: _DirectoryStamp, old: Path, exc: BaseException
    ) -> ResultPublication | ResultInstallationError:
        # Keep any staged evidence until the directory and archive bindings
        # establish an outcome, including after an interrupted rollback.
        self.retain_work = True
        previous = self.previous
        displaced = PriorResult(old, previous.run_id) if previous is not None else None
        directory = self.prior.directory
        detail = str(exc) or "Installation interrupted"
        backup = (
            displaced
            if displaced is not None
            and self._generation_at(old, directory, displaced.run_id)
            else None
        )
        if self._generation_at(self.root, staged, run_id):
            self.retain_work = False
            warning = (
                ResultCleanupWarning(backup, f"{detail}. Prior files retained")
                if backup is not None
                else None
            )
            return ResultPublication(
                self.root,
                warning,
                exc,
                old if displaced is not None and backup is None else None,
            )

        pending = self._generation_at(self.staged, staged, run_id)
        interrupted = isinstance(exc, KeyboardInterrupt)
        if pending and backup is not None:
            try:
                if os.path.lexists(self.root):
                    raise OSError("Destination is occupied")
                os.rename(old, self.root)
            except (OSError, KeyboardInterrupt) as rollback:
                detail += f". Rollback: {str(rollback) or 'interrupted'}"
                interrupted = interrupted or isinstance(rollback, KeyboardInterrupt)
            if not self._generation_at(old, directory, backup.run_id):
                backup = None
        retained = (
            previous
            if previous is not None
            and self._generation_at(self.root, directory, previous.run_id)
            else None
        )
        self.retain_work = not pending or (
            previous is not None and retained is None and backup is None
        )
        locations = (self.root, self.staged, old) if self.retain_work else ()
        return ResultInstallationError(
            detail,
            previous=retained,
            recovery=backup,
            interrupted=interrupted,
            unverified_paths=locations,
        )

    def _remove_previous(self, old: Path) -> None:
        if _directory_stamp(old) != self.prior.directory:
            raise OSError(f"Prior directory changed during cleanup: {old}")
        directories = {old}
        for path, state in self.prior.files.items():
            member = safe_absolute(old / path.relative_to(self.root))
            if _file_stamp(member) != state:
                raise OSError(f"Prior file changed during cleanup: {member}")
            member.unlink()
            directories.update(p for p in member.parents if p.is_relative_to(old))
        for directory in sorted(directories, reverse=True):
            if not any(directory.iterdir()):
                directory.rmdir()
        if old.exists():
            raise OSError("Additional paths under the prior generation were preserved")
