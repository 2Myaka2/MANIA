"""Explicit, immutable plan-scoped contributions for extension API v1.

The candidate boundary uses exact distribution version pins. Enumeration reads
installed metadata only; extension code executes only after explicit selection.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from importlib import metadata
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, TypeVar

from mania._version import __version__
from mania.software_identity import DISTRIBUTION_NAME

if TYPE_CHECKING:
    from mania.run_config import Extension

EXTENSION_API_VERSION: Final = "mania.extension_api.v1"
EXTENSION_NAME_PATTERN = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
# Canonical PEP 440 spelling. The pin must also equal the installed version.
EXTENSION_VERSION_PATTERN = (
    r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?"
    r"(?:\.post[0-9]+)?(?:\.dev[0-9]+)?(?:\+[a-z0-9]+(?:\.[a-z0-9]+)*)?"
)


class ExtensionError(ValueError):
    """Missing, incompatible or conflicting explicitly selected extension."""


def _text(value: object) -> None:
    if type(value) is not str or not value or value != value.strip():
        raise ExtensionError("Extension identifiers must be nonempty stripped strings")


@dataclass(frozen=True)
class ExtensionMetadata:
    id: str
    distribution: str
    version: str
    api_version: str
    core_version_spec: str
    profile_ids: tuple[str, ...]
    schema_ids: tuple[str, ...]
    method_ids: tuple[str, ...]
    resource_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for value in (
            self.id,
            self.distribution,
            self.version,
            self.api_version,
            self.core_version_spec,
        ):
            _text(value)
        if self.api_version != EXTENSION_API_VERSION:
            raise ExtensionError("Unsupported extension API")
        if self.core_version_spec != f"=={__version__}":
            raise ExtensionError("Extension core version skew")
        for ids in (
            self.profile_ids,
            self.schema_ids,
            self.method_ids,
            self.resource_paths,
        ):
            if type(ids) is not tuple:
                raise ExtensionError("Duplicate or mutable declared identifiers")
            for value in ids:
                _text(value)
            if len(set(ids)) != len(ids):
                raise ExtensionError("Duplicate or mutable declared identifiers")
        for value in (self.id, self.distribution, *self.profile_ids):
            if not re.fullmatch(EXTENSION_NAME_PATTERN, value):
                raise ExtensionError("Invalid extension, distribution or profile name")
        if not self.profile_ids or not re.fullmatch(
            EXTENSION_VERSION_PATTERN, self.version
        ):
            raise ExtensionError("Extension must declare profiles and an exact version")
        if any(not schema.endswith((".v1", ".v0.1")) for schema in self.schema_ids):
            raise ExtensionError("Unsupported schema version for extension API v1")


@dataclass(frozen=True)
class MappedCAHooks:
    """Optional operations owned by a selected mapped-atom profile."""

    read_reference: Callable[..., Any]
    read_mapping: Callable[..., Any]
    accumulator: Callable[..., Any]
    select_atoms: Callable[..., Any]
    bind_file: Callable[..., Any]
    write_evidence: Callable[..., Any]
    read_evidence: Callable[..., Any]


@dataclass(frozen=True)
class OutputHooks:
    """A complete output provider, including independent read-back."""

    bindings_reader: Callable[..., Any]
    run_artifacts: Callable[..., Any]
    run_executor: Callable[..., Any]
    run_validator: Callable[..., Any]


@dataclass(frozen=True)
class RunHooks:
    policy_factory: Callable[..., Any] | None = None
    outputs: OutputHooks | None = None
    mapped_ca: MappedCAHooks | None = None

    def __post_init__(self) -> None:
        if self.policy_factory is not None and not callable(self.policy_factory):
            raise ExtensionError("Invalid policy factory")
        for group, expected in (
            (self.outputs, OutputHooks),
            (self.mapped_ca, MappedCAHooks),
        ):
            if group is not None and (
                type(group) is not expected
                or not all(callable(hook) for hook in vars(group).values())
            ):
                raise ExtensionError("Incomplete profile hooks")


@dataclass(frozen=True)
class ExtensionContribution:
    metadata: ExtensionMetadata
    profile_id: str
    reference_factories: Mapping[str, Callable[..., object]]
    policy_factories: Mapping[str, Callable[..., object]]
    schema_validators: Mapping[str, Callable[..., object]]
    method_callables: Mapping[str, Callable[..., object]]
    run_factory: Callable[[], RunHooks] | None = None

    def __post_init__(self) -> None:
        if type(self.metadata) is not ExtensionMetadata:
            raise ExtensionError("Exact extension metadata required")
        self.metadata.__post_init__()
        if self.run_factory is not None and not callable(self.run_factory):
            raise ExtensionError("Invalid profile adapter factory")
        if self.profile_id not in self.metadata.profile_ids:
            raise ExtensionError("Undeclared selected profile")
        seen: set[str] = set()
        for name in (
            "reference_factories",
            "policy_factories",
            "schema_validators",
            "method_callables",
        ):
            values = getattr(self, name)
            if not isinstance(values, Mapping):
                raise ExtensionError("Contribution registrations require mappings")
            copy = dict(values)
            for key, value in copy.items():
                _text(key)
                if not callable(value) or key in seen:
                    raise ExtensionError(
                        "Invalid or conflicting contribution identifier"
                    )
                seen.add(key)
            object.__setattr__(self, name, MappingProxyType(copy))
        if not set(self.schema_validators).issubset(self.metadata.schema_ids):
            raise ExtensionError("Undeclared schema validator")
        if not set(self.method_callables).issubset(self.metadata.method_ids):
            raise ExtensionError("Undeclared method callable")


def enumerate_extension_metadata() -> tuple[tuple[str, str, str, str], ...]:
    """Return entry-point ID/distribution/version/target without importing it."""
    result = []
    for entry in metadata.entry_points(group="mania.extensions"):
        if entry.dist is None:
            raise ExtensionError("Entry point has no installed distribution")
        result.append(
            (entry.name, entry.dist.metadata["Name"], entry.dist.version, entry.value)
        )
    return tuple(result)


def load_selected_extension(
    id: str,
    version_spec: str,
    profile_id: str,
) -> ExtensionContribution:
    """Load one requested, exactly pinned candidate profile, without global state."""
    contribution, _ = _resolve_contribution(id, version_spec, profile_id)
    return contribution


def _resolve_contribution(
    id: str, version_spec: str, profile_id: str
) -> tuple[ExtensionContribution, metadata.Distribution]:
    for value in (id, version_spec, profile_id):
        _text(value)
    selected = [
        entry
        for entry in metadata.entry_points(group="mania.extensions")
        if entry.name == id
    ]
    if len(selected) != 1:
        raise ExtensionError("Selected extension is missing or duplicate")
    entry = selected[0]
    dist = entry.dist
    if dist is None or version_spec != f"=={dist.version}":
        raise ExtensionError(
            "Selected extension requires an exact matching version pin"
        )
    if metadata.version(DISTRIBUTION_NAME) != __version__:
        raise ExtensionError("Installed core version skew")
    requires = dist.requires or []
    if requires != [f"{DISTRIBUTION_NAME}=={__version__}"]:
        raise ExtensionError("Extension must depend exactly on the installed core")
    try:
        distribution = dist.metadata["Name"]
    except KeyError as exc:
        raise ExtensionError("Selected distribution has no name") from exc
    # The explicitly selected entry point is trusted Python. No other entry
    # point is loaded, including when this selected factory is invalid.
    try:
        factory = entry.load()
    except (ImportError, AttributeError) as exc:
        raise ExtensionError("Cannot load the selected extension entry point") from exc
    if not callable(factory):
        raise ExtensionError("Selected extension entry point must be callable")
    contributions = factory()
    if type(contributions) is not tuple or not contributions:
        raise ExtensionError("Extension must return immutable profile contributions")
    profiles: set[str] = set()
    chosen = None
    expected_metadata = None
    for contribution in contributions:
        if type(contribution) is not ExtensionContribution:
            raise ExtensionError("Invalid contribution type")
        contribution.__post_init__()
        declared = contribution.metadata
        if (
            declared.id != id
            or declared.distribution != distribution
            or declared.version != dist.version
        ):
            raise ExtensionError("Installed and declared extension identities conflict")
        if expected_metadata is not None and declared != expected_metadata:
            raise ExtensionError("Conflicting metadata across profiles")
        expected_metadata = declared
        if contribution.profile_id in profiles:
            raise ExtensionError("Duplicate profile contributions")
        profiles.add(contribution.profile_id)
        if contribution.profile_id == profile_id:
            chosen = contribution
    if chosen is None:
        raise ExtensionError("Requested profile is unavailable")
    if profiles != set(chosen.metadata.profile_ids):
        raise ExtensionError("Declared profile roster differs from contributions")
    return chosen, dist


def _is_resource(name: str) -> bool:
    path = PurePosixPath(name)
    return (
        not name.partition("/")[0].endswith((".dist-info", ".egg-info"))
        and path.name != "py.typed"
        and path.suffix not in {".py", ".pyi", ".pyc", ".pyo", ".so", ".pyd"}
    )


def _verified_resources(
    dist: metadata.Distribution, paths: tuple[str, ...]
) -> dict[str, str]:
    """Hash the declared data files of the distribution owning the entry point."""
    from mania.artifact_inventory_io import stream_file_sha256
    from mania.input_binding import portable_path
    from mania.output_paths import require_input_file

    expected = {portable_path(name) for name in paths}
    installed = dist.files
    if installed is None:
        raise ExtensionError("Selected distribution has no file inventory")
    resources = [name for item in installed if _is_resource(name := str(item))]
    if len(resources) != len(expected) or set(resources) != expected:
        raise ExtensionError("Incomplete or unexpected extension resource inventory")
    return {
        name: stream_file_sha256(require_input_file(Path(str(dist.locate_file(name)))))
        for name in sorted(expected)
    }


@dataclass(frozen=True)
class ResolvedExtension:
    choice: "Extension"
    contribution: ExtensionContribution
    resource_digests: Mapping[str, str]

    @cached_property
    def hooks(self) -> RunHooks:
        from mania.run_config import RunPreflightError

        factory = self.contribution.run_factory
        if factory is None:
            return RunHooks()
        try:
            hooks = factory()
            if type(hooks) is not RunHooks:
                raise ExtensionError("Invalid extension run adapter")
            hooks.__post_init__()
            return hooks
        except (ValueError, OSError) as exc:
            raise RunPreflightError(str(exc)) from exc


def resolve_extensions(choices: Sequence["Extension"]) -> tuple[ResolvedExtension, ...]:
    """Resolve explicit selections and verify evidence before using hooks."""
    from mania.run_config import RunPreflightError

    resolved = []
    try:
        for choice in choices:
            contribution, dist = _resolve_contribution(
                choice.id, choice.version, choice.profile
            )
            digests = _verified_resources(dist, contribution.metadata.resource_paths)
            resolved.append(
                ResolvedExtension(choice, contribution, MappingProxyType(digests))
            )
    except (ValueError, OSError, metadata.PackageNotFoundError) as exc:
        raise RunPreflightError(str(exc)) from exc
    return tuple(resolved)


_Hook = TypeVar("_Hook")


def _provider(
    extensions: Sequence[ResolvedExtension],
    capability: Callable[[RunHooks], _Hook | None],
    name: str,
) -> tuple["Extension", _Hook]:
    from mania.run_config import RunPreflightError

    matches = [
        (extension.choice, hook)
        for extension in extensions
        if (hook := capability(extension.hooks)) is not None
    ]
    if len(matches) != 1:
        raise RunPreflightError(f"Expected one explicitly selected {name} provider")
    return matches[0]


def output_provider(
    extensions: Sequence[ResolvedExtension], *, identity: object | None = None
) -> tuple["Extension", OutputHooks]:
    from mania.run_config import RunPreflightError

    choice, hooks = _provider(extensions, lambda run: run.outputs, "output")
    if identity is not None and choice.profile != identity:
        raise RunPreflightError("Output provider differs from the planned profile")
    return choice, hooks


def mapped_ca_provider(extensions: Sequence[ResolvedExtension]) -> MappedCAHooks:
    _, hooks = _provider(extensions, lambda run: run.mapped_ca, "mapped-CA")
    return hooks


def policy_provider(extensions: Sequence[ResolvedExtension]) -> Callable[..., Any]:
    _, factory = _provider(extensions, lambda run: run.policy_factory, "QC policy")
    return factory
