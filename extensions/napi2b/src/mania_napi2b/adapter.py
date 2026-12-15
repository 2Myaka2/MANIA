"""Explicit declarations for the separately installed NaPi2b distribution."""

from dataclasses import replace
from functools import partial

from mania.extensions import ExtensionContribution, MappedCAHooks, OutputHooks, RunHooks
from mania_napi2b import profile
from mania_napi2b.canonical_reference_io import read_canonical_reference
from mania_napi2b.canonical_residue_mapping_io import read_canonical_residue_mapping

_RESOURCES = (
    "mania_napi2b/data/canonical/slc34a2_o95436_reference.json",
    "mania_napi2b/data/publication/contact_definition_authority_v1.json",
)


def _activate(profile_id: str) -> RunHooks:
    active = profile.activate_run_profile(profile_id)
    if active.profile_id != profile_id:
        raise ValueError("Selected profile identity changed")
    if profile_id == "napi2b.dataset.v1":
        return RunHooks(
            policy_factory=active.policy_factory,
            outputs=OutputHooks(
                bindings_reader=active.bindings_reader,
                run_artifacts=active.run_artifacts,
                run_executor=active.run_executor,
                run_validator=active.run_validator,
            ),
        )
    if profile_id == "napi2b.legacy.v1":
        return RunHooks(
            policy_factory=active.policy_factory,
            mapped_ca=MappedCAHooks(
                read_reference=read_canonical_reference,
                read_mapping=read_canonical_residue_mapping,
                accumulator=active.legacy_rmsd_factory,
                select_atoms=profile.select_mapped_ca_atoms,
                bind_file=profile.bind_file,
                write_evidence=profile.write_rmsd_evidence,
                read_evidence=profile.read_rmsd_evidence,
            ),
        )
    raise ValueError("Unknown NaPi2b profile")


def get_extension() -> tuple[ExtensionContribution, ...]:
    """Keep the original algorithm and persistence modules byte-for-byte intact."""
    return tuple(
        replace(
            item,
            metadata=replace(item.metadata, resource_paths=_RESOURCES),
            run_factory=partial(_activate, item.profile_id),
        )
        for item in profile.get_extension()
    )
