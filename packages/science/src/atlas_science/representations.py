"""Outcome-free, versioned molecular feature inputs for representation ablations.

This module does not perform network or filesystem I/O, fit models, or release labels.
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Protocol, Self

import numpy as np
from atlas_domain.hashing import content_hash
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field, model_validator
from rdkit import Chem, rdBase

from atlas_science.features import FEATURE_VERSION, ROLE_ORDER, feature_matrix
from atlas_science.records import Candidate

Representation = Literal["rdkit", "molmim", "combined"]
EvidenceKind = Literal["provider_response", "synthetic_test"]
FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
PREPROCESSING_VERSION = "rdkit-canonical-isomeric-v1"
LAYOUT_VERSION = "role-separated-representations-v1"


class Immutable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)


class MolMIMIdentity(Immutable):
    provider: Literal["nvidia_nim_molmim"] = "nvidia_nim_molmim"
    model_name: Literal["molmim"] = "molmim"
    model_version: str = Field(min_length=1, max_length=200)
    model_revision: Digest
    inference_config_hash: Digest
    embedding_dim: int = Field(strict=True, ge=1, le=16384)
    preprocessing_version: str = Field(min_length=1, max_length=200)
    canonicalizer_version: str = Field(min_length=1, max_length=200)


def canonical_input(smiles: str) -> None:
    if not smiles:
        raise ValueError("An absent role is not a provider input")
    molecule = Chem.MolFromSmiles(smiles)
    if molecule is None or Chem.MolToSmiles(molecule) != smiles:
        raise ValueError("Provider inputs must be valid canonical SMILES")


class EmbeddingResponse(Immutable):
    embeddings: tuple[tuple[FiniteNumber, ...], ...]


class EmbeddingBatch(Immutable):
    identity: MolMIMIdentity
    canonical_smiles: tuple[str, ...] = Field(min_length=1, max_length=4096)
    embeddings: tuple[tuple[FiniteNumber, ...], ...]
    source_response_hash: Digest
    evidence_kind: EvidenceKind

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if len(set(self.canonical_smiles)) != len(self.canonical_smiles):
            raise ValueError("Duplicate provider inputs")
        if len(self.embeddings) != len(self.canonical_smiles):
            raise ValueError("Embedding response row count differs from requested inputs")
        if any(len(vector) != self.identity.embedding_dim for vector in self.embeddings):
            raise ValueError("Embedding dimension differs from the pinned identity")
        if (
            self.identity.preprocessing_version != PREPROCESSING_VERSION
            or self.identity.canonicalizer_version != rdBase.rdkitVersion
        ):
            raise ValueError("Embedding preprocessing does not match this runtime")
        for smiles in self.canonical_smiles:
            canonical_input(smiles)
        return self

    @property
    def artifact_hash(self) -> str:
        return content_hash(self.model_dump(mode="json"))


def verify_embedding_artifact(raw: bytes, expected_hash: str) -> EmbeddingBatch:
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Embedding artifact exceeds the supported size")
    batch = EmbeddingBatch.model_validate_json(raw)
    if batch.artifact_hash != expected_hash:
        raise ValueError("Embedding artifact content hash mismatch")
    return batch


class MolecularEmbedder(Protocol):
    """A future transport must return validated artifacts for the exact request order."""

    def embed(self, canonical_smiles: Sequence[str]) -> EmbeddingBatch: ...


def embedding_cache_key(
    smiles: str, identity: MolMIMIdentity, evidence_kind: EvidenceKind = "provider_response"
) -> str:
    canonical_input(smiles)
    return content_hash(
        {
            "canonical_smiles": smiles,
            "identity": identity.model_dump(mode="json"),
            "evidence_kind": evidence_kind,
        }
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate response field")
        result[key] = value
    return result


def parse_embedding_response(
    raw: bytes,
    requested: Sequence[str],
    identity: MolMIMIdentity,
    *,
    evidence_kind: EvidenceKind = "provider_response",
) -> EmbeddingBatch:
    """Validate the documented /embedding payload without assuming hosted availability."""
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Embedding response exceeds the supported size")
    response = EmbeddingResponse.model_validate(json.loads(raw, object_pairs_hook=_unique_object))
    return EmbeddingBatch(
        identity=identity,
        canonical_smiles=tuple(requested),
        embeddings=response.embeddings,
        source_response_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
        evidence_kind=evidence_kind,
    )


class EmbeddingUnavailable(ValueError):
    pass


@dataclass(frozen=True)
class RepresentationMatrix:
    values: NDArray[np.float64]
    candidate_ids: tuple[str, ...]
    representation: Representation
    candidate_input_hash: str
    identity: MolMIMIdentity | None
    embedding_artifact_hashes: tuple[str, ...]
    evidence_kind: EvidenceKind | None
    absent_roles: tuple[tuple[str, ...], ...]

    def manifest(self) -> dict[str, Any]:
        return {
            "layout_version": LAYOUT_VERSION,
            "representation": self.representation,
            "candidate_ids": list(self.candidate_ids),
            "candidate_input_hash": self.candidate_input_hash,
            "role_order": list(ROLE_ORDER),
            "shape": list(self.values.shape),
            "dtype": "float64",
            "rdkit_feature_version": FEATURE_VERSION if self.representation != "molmim" else None,
            "identity": self.identity.model_dump(mode="json") if self.identity else None,
            "embedding_artifact_hashes": list(self.embedding_artifact_hashes),
            "evidence_kind": self.evidence_kind,
            "absent_roles": [list(r) for r in self.absent_roles],
            "feature_hash": content_hash(self.values.tolist()),
        }

    @property
    def artifact_hash(self) -> str:
        return content_hash(self.manifest())


def representation_matrix(
    candidates: Sequence[Candidate],
    representation: Representation,
    batches: Sequence[EmbeddingBatch] = (),
    *,
    allow_synthetic: bool = False,
) -> RepresentationMatrix:
    if representation not in {"rdkit", "molmim", "combined"}:
        raise ValueError("Unknown representation")
    ids = tuple(c.candidate_id for c in candidates)
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate candidate inputs")
    roles: list[dict[str, str]] = [
        {m.role: m.canonical_smiles for m in c.molecules} for c in candidates
    ]
    if any(
        len(c.molecules) != len(ROLE_ORDER) or set(row) != set(ROLE_ORDER)
        for c, row in zip(candidates, roles, strict=True)
    ):
        raise ValueError("Feature schema requires exactly one molecule per role")
    identity: MolMIMIdentity | None = None
    evidence: EvidenceKind | None = None
    consumed: set[str] = set()
    if representation == "rdkit":
        if batches:
            raise ValueError("The RDKit arm cannot consume embedding artifacts")
        values = feature_matrix(candidates)
    else:
        if not batches:
            raise EmbeddingUnavailable("MolMIM features require verified embedding artifacts")
        identity, evidence = batches[0].identity, batches[0].evidence_kind
        if evidence == "synthetic_test" and not allow_synthetic:
            raise ValueError("Synthetic embeddings are test evidence, not provider results")
        vectors: dict[str, tuple[float, ...]] = {}
        sources: dict[str, str] = {}
        for batch in batches:
            if batch.identity != identity or batch.evidence_kind != evidence:
                raise ValueError("Mixed model revisions, preprocessing or evidence kinds")
            for smiles, vector in zip(batch.canonical_smiles, batch.embeddings, strict=True):
                if smiles in vectors:
                    raise ValueError("Duplicate molecule across embedding artifacts")
                vectors[smiles], sources[smiles] = vector, batch.artifact_hash
        rows: list[list[float]] = []
        for row in roles:
            values_for_candidate: list[float] = []
            for role in ROLE_ORDER:
                smiles = row[role]
                if not smiles:
                    values_for_candidate.extend([0.0] * identity.embedding_dim)
                elif smiles not in vectors:
                    raise EmbeddingUnavailable(f"No embedding artifact for molecular role {role}")
                else:
                    values_for_candidate.extend(vectors[smiles])
                    consumed.add(sources[smiles])
            rows.append(values_for_candidate)
        values = np.asarray(rows, dtype=np.float64).reshape(
            len(candidates), len(ROLE_ORDER) * identity.embedding_dim
        )
        if representation == "combined":
            values = np.concatenate((feature_matrix(candidates), values), axis=1)
    values.setflags(write=False)
    return RepresentationMatrix(
        values=values,
        candidate_ids=ids,
        representation=representation,
        candidate_input_hash=content_hash([c.model_dump(mode="json") for c in candidates]),
        identity=identity,
        embedding_artifact_hashes=tuple(sorted(consumed)),
        evidence_kind=evidence,
        absent_roles=tuple(tuple(role for role in ROLE_ORDER if not row[role]) for row in roles),
    )
