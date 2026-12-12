"""Explicit directory relocation for names retained in original NAMD evidence."""

from pathlib import Path
from typing import Literal

from pydantic import Field

from mania.output_paths import safe_absolute
from mania.preprocessing.namd_authority import AuthorityModel, Text
from mania.run_config import _path


class DirectoryBinding(AuthorityModel):
    original: Text
    local: Text


class SourceRelocation(AuthorityModel):
    schema_version: Literal["mania.namd_source_relocation.v1"]
    directories: tuple[DirectoryBinding, ...] = Field(min_length=1, max_length=256)


def _literal(spelling: str) -> Path:
    path = _path(spelling)
    if str(path) != spelling or spelling.startswith("//"):
        raise ValueError(f"Noncanonical relocation path: {spelling!r}")
    return path


class RelocatedDirectories:
    """Translate only declared directory trees. Never open an original path."""

    def __init__(self, root: Path, mapping: SourceRelocation):
        self.directories: dict[Path, Path] = {}
        self.used: set[Path] = set()
        for directory in mapping.directories:
            original, relative = _literal(directory.original), _literal(directory.local)
            if (
                not original.is_absolute()
                or original == original.parent
                or relative.is_absolute()
            ):
                raise ValueError(
                    "Require an absolute original directory below / and a "
                    "workspace-relative local relocation directory"
                )
            local = safe_absolute(root / relative)
            if not local.is_dir():
                raise ValueError(f"Missing local relocation directory: {local}")
            if any(
                original.is_relative_to(prior)
                or prior.is_relative_to(original)
                or local.is_relative_to(bound)
                or bound.is_relative_to(local)
                for prior, bound in self.directories.items()
            ):
                raise ValueError("Overlapping or repeated relocation directories")
            self.directories[original] = local

    def resolve(self, spelling: str, config: Path) -> Path:
        name = _literal(spelling)
        for original, local in self.directories.items():
            if (
                name.is_absolute()
                and name.is_relative_to(original)
                and name != original
            ):
                target = local / name.relative_to(original)
            elif not name.is_absolute() and config.parent.is_relative_to(local):
                # NAMD resolves relative names from the original config directory.
                target = config.parent / name
            else:
                continue
            self.used.add(original)
            return safe_absolute(target)
        raise ValueError(f"{config}: no relocation binding for original {spelling!r}")

    def check_used(self) -> None:
        if self.used != self.directories.keys():
            raise ValueError("Unused relocation directory binding")
