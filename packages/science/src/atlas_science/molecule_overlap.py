"""Role-aware molecule identity overlap; no outcomes or provider I/O."""

from collections.abc import Sequence
from typing import Any

from atlas_domain.hashing import content_hash

from atlas_science.features import ROLE_ORDER
from atlas_science.records import Candidate
from atlas_science.splits import SplitManifest


def molecule_overlap(candidates: Sequence[Candidate], split: SplitManifest) -> dict[str, Any]:
    by_id = {candidate.candidate_id: candidate for candidate in candidates}
    if len(by_id) != len(candidates):
        raise ValueError("Duplicate candidate inputs")
    partitions = {
        "train": split.train_ids,
        "calibration": split.calibration_ids,
        "campaign": split.campaign_ids,
        "ood_test": split.ood_test_ids,
    }
    assigned = [cid for ids in partitions.values() for cid in ids]
    if len(set(assigned)) != len(assigned) or set(assigned) != set(by_id):
        raise ValueError("Split must cover candidate inputs exactly once")
    roles: dict[str, dict[str, str]] = {}
    for cid, candidate in by_id.items():
        row: dict[str, str] = {m.role: m.canonical_smiles for m in candidate.molecules}
        if len(candidate.molecules) != len(ROLE_ORDER) or set(row) != set(ROLE_ORDER):
            raise ValueError("Exactly one molecular input per role is required")
        roles[cid] = row

    def role_sets(ids: Sequence[str]) -> dict[str, set[str]]:
        return {role: {roles[cid][role] for cid in ids if roles[cid][role]} for role in ROLE_ORDER}

    train = role_sets(split.train_ids)
    train_all = set().union(*train.values())
    comparisons: dict[str, Any] = {}
    for partition, ids in partitions.items():
        if partition == "train":
            continue
        held = role_sets(ids)
        held_all = set().union(*held.values())
        per_role = {}
        for role in ROLE_ORDER:
            present = [cid for cid in ids if roles[cid][role]]
            seen_count = sum(roles[cid][role] in train[role] for cid in present)
            per_role[role] = {
                "train_unique_count": len(train[role]),
                "held_out_unique_count": len(held[role]),
                "shared_unique_count": len(train[role] & held[role]),
                "held_out_only_count": len(held[role] - train[role]),
                "shared_molecule_hashes": sorted(content_hash(s) for s in train[role] & held[role]),
                "present_candidate_count": len(present),
                "absent_candidate_count": len(ids) - len(present),
                "seen_in_train_candidate_count": seen_count,
                "seen_in_train_fraction_among_present": seen_count / len(present)
                if present
                else None,
            }
        fully_seen = sum(
            all(not row[role] or row[role] in train[role] for role in ROLE_ORDER)
            for row in (roles[cid] for cid in ids)
        )
        seen_substrates = sum(
            all(roles[cid][role] and roles[cid][role] in train[role] for role in ("aryl", "amine"))
            for cid in ids
        )
        comparisons[partition] = {
            "candidate_count": len(ids),
            "by_role": per_role,
            "shared_unique_count_any_role": len(train_all & held_all),
            "held_out_unique_count_any_role": len(held_all),
            "all_present_roles_seen_in_train_count": fully_seen,
            "both_substrate_identities_seen_in_train_count": seen_substrates,
            "both_substrate_identities_seen_in_train_fraction": seen_substrates / len(ids)
            if ids
            else None,
        }
    return {
        "schema_version": "1.0",
        "reference_partition": "train",
        "identity": "exact_canonical_smiles",
        "empty_smiles_excluded": True,
        "comparisons": comparisons,
        "pretraining_overlap": "unknown_not_measured_by_this_audit",
    }
