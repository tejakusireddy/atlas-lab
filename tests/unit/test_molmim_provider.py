import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from atlas_science.molmim_provider import (
    BudgetExceeded,
    CacheConflict,
    EmbeddingCache,
    MolMIMClient,
    ProviderError,
)
from atlas_science.representations import EmbeddingBatch, parse_embedding_response

from tests.scientific.test_representations import identity


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://remote.example/embedding",
        "https://user:secret@remote.example/embedding",
        "https://remote.example/generate",
        "https://remote.example/embedding?token=secret",
        "https://remote.example/embedding#fragment",
    ],
)
def test_unapproved_endpoints_are_rejected(endpoint: str, tmp_path: Path) -> None:
    with pytest.raises(ProviderError):
        MolMIMClient(
            endpoint,
            identity(),
            deployment_verified=True,
            max_requests=1,
            max_molecules=2,
            token_file=tmp_path / "token",
        )


def test_attestation_auth_and_budgets_required() -> None:
    with pytest.raises(ProviderError, match="external bearer"):
        MolMIMClient(
            "https://remote.example/embedding",
            identity(),
            deployment_verified=True,
            max_requests=1,
            max_molecules=2,
        )
    with pytest.raises(ProviderError, match="Verify"):
        MolMIMClient(
            "http://127.0.0.1:8000/embedding",
            identity(),
            deployment_verified=False,
            max_requests=1,
            max_molecules=2,
            allow_loopback_http=True,
        )


def test_network_failure_is_redacted_and_does_not_retry(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("synthetic-private-token")
    client = MolMIMClient(
        "https://provider.example/embedding",
        identity(),
        deployment_verified=True,
        max_requests=1,
        max_molecules=2,
        token_file=token,
        evidence_kind="synthetic_test",
    )
    client.opener = Mock(open=Mock(side_effect=TimeoutError("synthetic-private-token")))
    with pytest.raises(ProviderError) as error:
        client.embed(["C"])
    assert "synthetic-private-token" not in str(error.value)
    with pytest.raises(BudgetExceeded):
        client.embed(["N"])
    assert client.opener.open.call_count == 1
    assert client.report()["failure_count"] == 1
    assert client.report()["billed_cost"] is None
    assert "synthetic-private-token" not in json.dumps(client.report())


def test_concurrent_calls_cannot_exceed_request_budget() -> None:
    client = MolMIMClient(
        "http://127.0.0.1:8000/embedding",
        identity(),
        deployment_verified=True,
        max_requests=1,
        max_molecules=2,
        allow_loopback_http=True,
        evidence_kind="synthetic_test",
    )

    class FixtureResponse(io.BytesIO):
        status = 200

    def response() -> FixtureResponse:
        return FixtureResponse(b'{"embeddings":[[1,2]]}')

    client.opener = Mock(open=Mock(side_effect=lambda *args, **kwargs: response()))
    with ThreadPoolExecutor(max_workers=2) as workers:
        futures = [workers.submit(client.embed, [s]) for s in ("C", "N")]
        outcomes: list[EmbeddingBatch | None] = []
        for future in futures:
            try:
                outcomes.append(future.result())
            except BudgetExceeded:
                outcomes.append(None)
    assert sum(value is None for value in outcomes) == 1
    assert client.opener.open.call_count == 1


def test_cache_atomic_conflicts_and_content_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_raw = b'{"embeddings":[[1,2],[3,4]]}'
    first = parse_embedding_response(
        first_raw, ["C", "N"], identity(), evidence_kind="synthetic_test"
    )
    with pytest.raises(ValueError, match="Synthetic"):
        EmbeddingCache(tmp_path / "production").put(first, first_raw)
    cache = EmbeddingCache(tmp_path / "test", allow_synthetic=True)
    cache.put(first, first_raw)
    cache.put(first, first_raw)
    assert cache.get("C", identity(), "synthetic_test") == first
    assert cache.get("O", identity(), "synthetic_test") is None
    assert cache.get("C", identity(model_revision="sha256:" + "2" * 64), "synthetic_test") is None
    changed_raw = b'{"embeddings":[[9,2]]}'
    changed = parse_embedding_response(
        changed_raw, ["C"], identity(), evidence_kind="synthetic_test"
    )
    with pytest.raises(CacheConflict):
        cache.put(changed, changed_raw)
    raw = b'{"embeddings":[[5,6]]}'
    new = parse_embedding_response(raw, ["O"], identity(), evidence_kind="synthetic_test")
    with monkeypatch.context() as scoped:
        scoped.setattr(
            "atlas_science.molmim_provider.os.replace", Mock(side_effect=OSError("crash"))
        )
        with pytest.raises(OSError):
            cache.put(new, raw)
    assert cache.get("O", identity(), "synthetic_test") is None
    assert cache.get("C", identity(), "synthetic_test") == first
    cache.put(new, raw)
    assert cache.get("O", identity(), "synthetic_test") == new
    path = cache.root / "responses" / (first.source_response_hash[7:] + ".json")
    path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="hash mismatch"):
        cache.get("N", identity(), "synthetic_test")
