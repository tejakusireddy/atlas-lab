import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from atlas_science.molmim_provider import (
    EmbeddingCache,
    MolMIMClient,
    ProviderError,
    collect_embeddings,
)
from atlas_science.representations import representation_matrix

from tests.scientific.test_representation_inventory import candidates
from tests.scientific.test_representations import identity

pytestmark = pytest.mark.integration


@pytest.fixture
def service() -> Iterator[tuple[str, dict[str, Any]]]:
    state: dict[str, Any] = {
        "calls": 0,
        "tokens": [],
        "mode": "success",
        "redirect_target_calls": 0,
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            if self.path != "/embedding":
                state["redirect_target_calls"] += 1
                self.send_response(500)
                self.end_headers()
                return
            state["calls"] += 1
            state["tokens"].append(self.headers.get("Authorization"))
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if state["mode"] == "redirect":
                self.send_response(302)
                self.send_header("Location", "/leak")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {"embeddings": [[float(len(s)), 2.0] for s in body["sequences"]]}
                ).encode()
            )

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/embedding", state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def test_real_http_sample_then_inventory_uses_only_missing_inputs(
    service: tuple[str, dict[str, Any]], tmp_path: Path
) -> None:
    endpoint, state = service
    token = tmp_path / "token"
    token.write_text("synthetic-first-token")
    client = MolMIMClient(
        endpoint,
        identity(),
        deployment_verified=True,
        max_requests=3,
        max_molecules=4,
        token_file=token,
        allow_loopback_http=True,
        evidence_kind="synthetic_test",
    )
    cache = EmbeddingCache(tmp_path / "cache", allow_synthetic=True)
    first, report = collect_embeddings(["C", "N"], client, cache, batch_size=2)
    assert report["status"] == "complete" and len(first) == 1 and state["calls"] == 1
    token.write_text("synthetic-rotated-token")
    full, report = collect_embeddings(["C", "N", "O", "P"], client, cache, batch_size=2)
    assert report["cache_hits"] == 2 and report["new_molecules"] == 2
    assert report["new_request_count"] == 1
    assert report["coverage_scope"] == "requested_inputs_only"
    assert state["calls"] == 2 and len(full) == 2
    assert state["tokens"] == ["Bearer synthetic-first-token", "Bearer synthetic-rotated-token"]
    again, report = collect_embeddings(["C", "N", "O", "P"], client, cache, batch_size=2)
    assert report["cache_hits"] == 4 and state["calls"] == 2
    assert report["new_request_count"] == 0
    assert report["cache_read_latency_s"] >= 0
    assert report["collection_wall_time_s"] >= report["cache_read_latency_s"]
    matrix = representation_matrix(candidates(), "molmim", again, allow_synthetic=True)
    assert matrix.values.shape == (4, 10)
    assert report["provider"]["evidence_kind"] == "synthetic_test"
    assert "synthetic-first-token" not in json.dumps(report)
    for file in (tmp_path / "cache").rglob("*.json"):
        assert "synthetic-rotated-token" not in file.read_text()


def test_redirects_are_not_followed(service: tuple[str, dict[str, Any]]) -> None:
    endpoint, state = service
    state["mode"] = "redirect"
    client = MolMIMClient(
        endpoint,
        identity(),
        deployment_verified=True,
        max_requests=1,
        max_molecules=1,
        allow_loopback_http=True,
        evidence_kind="synthetic_test",
    )
    with pytest.raises(ProviderError, match="302"):
        client.embed(["C"])
    assert state["calls"] == 1 and state["redirect_target_calls"] == 0
