import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from atlas_science.features import feature_matrix
from atlas_science.representations import (
    PREPROCESSING_VERSION,
    EmbeddingBatch,
    EmbeddingUnavailable,
    MolMIMIdentity,
    embedding_cache_key,
    parse_embedding_response,
    representation_matrix,
    verify_embedding_artifact,
)
from rdkit import rdBase

from tests.scientific.test_representation_inventory import candidates


def identity(**changes: Any) -> MolMIMIdentity:
    return MolMIMIdentity.model_validate(
        {
            "model_version": "synthetic-test-fixture",
            "model_revision": "sha256:" + "1" * 64,
            "inference_config_hash": "sha256:" + "3" * 64,
            "embedding_dim": 2,
            "preprocessing_version": PREPROCESSING_VERSION,
            "canonicalizer_version": rdBase.rdkitVersion,
            **changes,
        }
    )


def batch() -> EmbeddingBatch:
    return parse_embedding_response(
        b'{"embeddings":[[1,11],[2,12],[3,13],[4,14]]}',
        ["C", "N", "O", "P"],
        identity(),
        evidence_kind="synthetic_test",
    )


def test_rdkit_matches_frozen_features_and_combined_preserves_role_layout() -> None:
    pool = candidates()
    baseline = representation_matrix(pool, "rdkit")
    assert np.array_equal(baseline.values, feature_matrix(pool))
    assert baseline.values.shape == (4, 1280)
    assert baseline.identity is None and baseline.embedding_artifact_hashes == ()
    embedded = representation_matrix(pool, "molmim", [batch()], allow_synthetic=True)
    combined = representation_matrix(pool, "combined", [batch()], allow_synthetic=True)
    assert embedded.values[0].tolist() == [1, 11, 2, 12, 3, 13, 4, 14, 0, 0]
    assert embedded.absent_roles == (("additive",),) * 4
    assert np.array_equal(combined.values[:, :1280], baseline.values)
    assert np.array_equal(combined.values[:, 1280:], embedded.values)
    assert combined.values.shape == (4, 1290)
    with pytest.raises(ValueError, match="read-only"):
        embedded.values[0, 0] = 99
    repeated = representation_matrix(pool, "molmim", [batch()], allow_synthetic=True)
    assert repeated.artifact_hash == embedded.artifact_hash
    assert embedded.manifest()["evidence_kind"] == "synthetic_test"
    assert embedded.artifact_hash != baseline.artifact_hash


def test_no_synthetic_or_missing_embedding_substitution() -> None:
    with pytest.raises(EmbeddingUnavailable):
        representation_matrix(candidates(), "molmim")
    with pytest.raises(ValueError, match="Synthetic"):
        representation_matrix(candidates(), "molmim", [batch()])
    partial = parse_embedding_response(
        b'{"embeddings":[[1,2]]}', ["C"], identity(), evidence_kind="synthetic_test"
    )
    with pytest.raises(EmbeddingUnavailable, match="amine"):
        representation_matrix(candidates(), "molmim", [partial], allow_synthetic=True)
    with pytest.raises(ValueError, match="RDKit arm"):
        representation_matrix(candidates(), "rdkit", [batch()])


@pytest.mark.parametrize(
    "raw",
    [
        b'{"embeddings":[]}',
        b'{"embeddings":[[1]]}',
        b'{"embeddings":[[1,2],[3,4]]}',
        b'{"embeddings":[[NaN,2]]}',
        b'{"embeddings":[[Infinity,2]]}',
        b'{"embeddings":[[true,2]]}',
        b'{"embeddings":[["1",2]]}',
        b'{"embeddings":[[1,2]],"unexpected":0}',
        b'{"embeddings":[[1,2]],"embeddings":[[3,4]]}',
        b"{",
    ],
)
def test_malformed_provider_response_rejected(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_embedding_response(raw, ["C"], identity(), evidence_kind="synthetic_test")


def test_cache_revision_isolation_and_artifact_modification_detection() -> None:
    original = batch()
    key = embedding_cache_key("C", identity())
    assert key != embedding_cache_key("C", identity(model_revision="sha256:" + "2" * 64))
    assert key != embedding_cache_key("C", identity(model_version="another-version"))
    assert key != embedding_cache_key("C", identity(), "synthetic_test")
    assert key != embedding_cache_key("N", identity())
    assert key != embedding_cache_key("C", identity(inference_config_hash="sha256:" + "4" * 64))
    assert (
        verify_embedding_artifact(original.model_dump_json().encode(), original.artifact_hash)
        == original
    )
    tampered = original.model_dump(mode="json")
    tampered["embeddings"][0][0] += 1
    with pytest.raises(ValueError, match="hash mismatch"):
        verify_embedding_artifact(json.dumps(tampered).encode(), original.artifact_hash)
    changed = EmbeddingBatch.model_validate(tampered)
    assert changed.artifact_hash != original.artifact_hash


def test_mixed_revisions_duplicate_inputs_and_preprocessing_are_rejected() -> None:
    original = batch()
    other = EmbeddingBatch.model_validate(
        {
            **original.model_dump(mode="json"),
            "identity": identity(model_revision="sha256:" + "2" * 64).model_dump(mode="json"),
        }
    )
    with pytest.raises(ValueError, match="Mixed"):
        representation_matrix(candidates(), "molmim", [original, other], allow_synthetic=True)
    with pytest.raises(ValueError, match="Duplicate molecule"):
        representation_matrix(candidates(), "molmim", [original, original], allow_synthetic=True)
    with pytest.raises(ValueError, match="Duplicate provider"):
        parse_embedding_response(
            b'{"embeddings":[[1,2],[3,4]]}', ["C", "C"], identity(), evidence_kind="synthetic_test"
        )
    with pytest.raises(ValueError, match="preprocessing"):
        parse_embedding_response(
            b'{"embeddings":[[1,2]]}',
            ["C"],
            identity(canonicalizer_version="other-runtime"),
            evidence_kind="synthetic_test",
        )
    with pytest.raises(ValueError, match="absent role"):
        embedding_cache_key("", identity())


def test_feature_boundary_has_no_file_or_oracle_access(monkeypatch: pytest.MonkeyPatch) -> None:
    validated = batch()
    pool = candidates()

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Feature assembly attempted filesystem access")

    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    result = representation_matrix(pool, "molmim", [validated], allow_synthetic=True)
    assert result.values.shape == (4, 10)
