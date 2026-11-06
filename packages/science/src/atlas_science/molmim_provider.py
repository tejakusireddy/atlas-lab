"""Explicitly enabled MolMIM transport, immutable artifacts and resumable collection.

Credentials and deployment identities are supplied by the operator outside Git.
"""

import fcntl
import hashlib
import json
import math
import os
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from atlas_domain.hashing import canonical_json, content_hash
from rdkit import rdBase

from atlas_science.representations import (
    PREPROCESSING_VERSION,
    EmbeddingBatch,
    EvidenceKind,
    MolMIMIdentity,
    canonical_input,
    embedding_cache_key,
    parse_embedding_response,
    verify_embedding_artifact,
)

MAX_RESPONSE = 8 * 1024 * 1024


class ProviderError(ValueError):
    pass


class BudgetExceeded(ProviderError):
    pass


class CacheConflict(ValueError):
    pass


def _read(path: Path, limit: int) -> bytes:
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > limit:
        raise ValueError("Expected a bounded regular file")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("File exceeds the supported size")
    return data


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


class MolMIMClient:
    def __init__(
        self,
        endpoint: str,
        identity: MolMIMIdentity,
        *,
        deployment_verified: bool,
        max_requests: int,
        max_molecules: int,
        token_file: Path | None = None,
        timeout_s: float = 30,
        allow_loopback_http: bool = False,
        evidence_kind: EvidenceKind = "provider_response",
    ) -> None:
        url = urlsplit(endpoint)
        loopback = url.hostname in {"127.0.0.1", "::1"}
        if (
            url.username
            or url.password
            or url.query
            or url.fragment
            or url.path != "/embedding"
            or not url.hostname
            or (
                url.scheme != "https"
                and not (url.scheme == "http" and loopback and allow_loopback_http)
            )
        ):
            raise ProviderError("Use HTTPS /embedding or an explicitly permitted loopback tunnel")
        try:
            port = url.port
        except ValueError:
            raise ProviderError("Invalid provider port") from None
        if port is not None and not 1 <= port <= 65535:
            raise ProviderError("Invalid provider port")
        if not loopback and token_file is None:
            raise ProviderError("Remote provider access requires an external bearer-token file")
        if not deployment_verified:
            raise ProviderError("Verify the served model revision before enabling requests")
        if (
            type(max_requests) is not int
            or not 1 <= max_requests <= 1000
            or type(max_molecules) is not int
            or not 1 <= max_molecules <= 4096
            or not math.isfinite(timeout_s)
            or not 0 < timeout_s <= 60
        ):
            raise ProviderError("Configure finite request, molecule and timeout budgets")
        if (
            identity.preprocessing_version != PREPROCESSING_VERSION
            or identity.canonicalizer_version != rdBase.rdkitVersion
        ):
            raise ProviderError("Provider preprocessing does not match this runtime")
        self.endpoint, self.identity, self.token_file = endpoint, identity, token_file
        self.max_requests, self.max_molecules, self.timeout_s = (
            max_requests,
            max_molecules,
            timeout_s,
        )
        self.evidence_kind = evidence_kind
        self._request_lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.attempted_molecules = 0
        self.last_response: bytes | None = None
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def embed(self, canonical_smiles: Sequence[str]) -> EmbeddingBatch:
        batch, _ = self.embed_exchange(canonical_smiles)
        return batch

    def embed_exchange(self, canonical_smiles: Sequence[str]) -> tuple[EmbeddingBatch, bytes]:
        with self._request_lock:
            batch = self._embed(canonical_smiles)
            assert self.last_response is not None
            return batch, self.last_response

    def _embed(self, canonical_smiles: Sequence[str]) -> EmbeddingBatch:
        smiles = tuple(canonical_smiles)
        if not smiles or len(set(smiles)) != len(smiles):
            raise ProviderError("Request nonempty unique molecule inputs")
        for value in smiles:
            canonical_input(value)
        if (
            len(self.calls) >= self.max_requests
            or self.attempted_molecules + len(smiles) > self.max_molecules
        ):
            raise BudgetExceeded("Provider request or molecule budget exhausted; no retry")
        payload = canonical_json({"sequences": list(smiles)})
        if len(payload) > 1024 * 1024:
            raise ProviderError("Embedding request exceeds the supported size")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token_file is not None:
            try:
                token = _read(self.token_file, 4096).decode("ascii").rstrip("\r\n")
                if not token or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
                    raise ValueError("Invalid bearer credential")
            except (OSError, ValueError):
                raise ProviderError("Provider credential file is unavailable or invalid") from None
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(
            self.endpoint, data=payload, headers=headers, method="POST"
        )
        self.last_response = None
        self.attempted_molecules += len(smiles)
        call: dict[str, Any] = {
            "request_hash": content_hash({"sequences": list(smiles)}),
            "molecule_count": len(smiles),
            "status": "failed",
        }
        self.calls.append(call)
        started = time.perf_counter()
        try:
            with self.opener.open(request, timeout=self.timeout_s) as response:
                if response.status != 200:
                    raise ProviderError("Provider returned an unexpected status")
                raw = response.read(MAX_RESPONSE + 1)
            batch = parse_embedding_response(
                raw, smiles, self.identity, evidence_kind=self.evidence_kind
            )
            self.last_response = raw
            call.update(
                status="succeeded", response_bytes=len(raw), artifact_hash=batch.artifact_hash
            )
            return batch
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise ProviderError(
                f"Provider HTTP failure {status}; request was not retried"
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise ProviderError(
                "Provider request failed or returned invalid data; no retry"
            ) from None
        finally:
            call["latency_s"] = time.perf_counter() - started

    def report(self) -> dict[str, Any]:
        return {
            "identity": self.identity.model_dump(mode="json"),
            "identity_verification": "operator_attested_not_server_attestation",
            "endpoint_hash": content_hash(self.endpoint),
            "evidence_kind": self.evidence_kind,
            "request_count": len(self.calls),
            "attempted_molecules": self.attempted_molecules,
            "failure_count": sum(c["status"] != "succeeded" for c in self.calls),
            "billed_cost": None,
            "gpu_seconds": None,
            "peak_vram_bytes": None,
            "calls": [dict(call) for call in self.calls],
        }


def _directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise ValueError("Cache directories must be owned by this user and not writable by others")


def _publish(path: Path, data: bytes, *, replace: bool = False) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.is_symlink() or _read(path, len(data)) != data:
                    raise CacheConflict("Existing immutable cache artifact differs") from None
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class EmbeddingCache:
    """One atomic ledger update publishes all keys in a validated provider batch."""

    def __init__(self, root: Path, *, allow_synthetic: bool = False) -> None:
        self.root, self.allow_synthetic = root, allow_synthetic
        for path in (root, root / "batches", root / "responses"):
            _directory(path)
        lock = root / ".lock"
        if lock.is_symlink():
            raise ValueError("Cache lock cannot be a symbolic link")
        self.lock_path = lock

    def _index(self) -> dict[str, str]:
        path = self.root / "index.json"
        if not path.exists():
            return {}
        if path.is_symlink():
            raise ValueError("Cache index cannot be a symbolic link")
        data = json.loads(_read(path, 16 * 1024 * 1024))
        if not isinstance(data, dict) or not all(
            isinstance(k, str)
            and isinstance(v, str)
            and len(k) == 71
            and len(v) == 71
            and k.startswith("sha256:")
            and v.startswith("sha256:")
            and all(c in "0123456789abcdef" for c in k[7:] + v[7:])
            for k, v in data.items()
        ):
            raise ValueError("Invalid cache index")
        return data

    def put(self, batch: EmbeddingBatch, raw_response: bytes) -> None:
        if batch.evidence_kind == "synthetic_test" and not self.allow_synthetic:
            raise ValueError("Synthetic cache writes require an explicit test namespace")
        parsed = parse_embedding_response(
            raw_response, batch.canonical_smiles, batch.identity, evidence_kind=batch.evidence_kind
        )
        if parsed.artifact_hash != batch.artifact_hash:
            raise ValueError("Raw provider response does not match the embedding artifact")
        keys = [
            embedding_cache_key(s, batch.identity, batch.evidence_kind)
            for s in batch.canonical_smiles
        ]
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            index = self._index()
            if any(key in index and index[key] != batch.artifact_hash for key in keys):
                raise CacheConflict("Refusing to replace an existing molecular cache identity")
            _publish(
                self.root / "responses" / (batch.source_response_hash[7:] + ".json"), raw_response
            )
            artifact = batch.model_dump_json().encode()
            if len(artifact) > MAX_RESPONSE:
                raise ValueError("Serialized embedding artifact exceeds the supported size")
            _publish(self.root / "batches" / (batch.artifact_hash[7:] + ".json"), artifact)
            updated = index | dict.fromkeys(keys, batch.artifact_hash)
            if len(json.dumps(updated)) > 16 * 1024 * 1024:
                raise ValueError("Cache index exceeds the supported size")
            _publish(
                self.root / "index.json", json.dumps(updated, sort_keys=True).encode(), replace=True
            )

    def get(
        self,
        smiles: str,
        identity: MolMIMIdentity,
        evidence_kind: EvidenceKind = "provider_response",
    ) -> EmbeddingBatch | None:
        if evidence_kind == "synthetic_test" and not self.allow_synthetic:
            raise ValueError("Synthetic cache reads require an explicit test namespace")
        key = embedding_cache_key(smiles, identity, evidence_kind)
        with self.lock_path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            digest = self._index().get(key)
            if digest is None:
                return None
            path = self.root / "batches" / (digest[7:] + ".json")
            if path.is_symlink():
                raise ValueError("Cache artifact cannot be a symbolic link")
            batch = verify_embedding_artifact(_read(path, MAX_RESPONSE), digest)
            if (
                batch.identity != identity
                or batch.evidence_kind != evidence_kind
                or smiles not in batch.canonical_smiles
            ):
                raise ValueError("Cached identity does not match the requested molecule")
            source = self.root / "responses" / (batch.source_response_hash[7:] + ".json")
            if source.is_symlink():
                raise ValueError("Cached response cannot be a symbolic link")
            raw = _read(source, MAX_RESPONSE)
            if "sha256:" + hashlib.sha256(raw).hexdigest() != batch.source_response_hash:
                raise ValueError("Cached response content hash mismatch")
            return batch


def collect_embeddings(
    smiles: Sequence[str], client: MolMIMClient, cache: EmbeddingCache, *, batch_size: int = 8
) -> tuple[list[EmbeddingBatch], dict[str, Any]]:
    if (
        not smiles
        or len(set(smiles)) != len(smiles)
        or type(batch_size) is not int
        or not 1 <= batch_size <= 128
    ):
        raise ValueError("Collect unique molecule inputs with a bounded batch size")
    for value in smiles:
        canonical_input(value)
    started = time.perf_counter()
    found: dict[str, EmbeddingBatch] = {}
    missing = []
    cache_started = time.perf_counter()
    for value in smiles:
        batch = cache.get(value, client.identity, client.evidence_kind)
        if batch is None:
            missing.append(value)
        else:
            found[batch.artifact_hash] = batch
    cache_hits = len(smiles) - len(missing)
    cache_read_latency_s = time.perf_counter() - cache_started
    new_request_count = 0
    for start in range(0, len(missing), batch_size):
        batch, raw = client.embed_exchange(missing[start : start + batch_size])
        cache.put(batch, raw)
        new_request_count += 1
        found[batch.artifact_hash] = batch
    return [found[key] for key in sorted(found)], {
        "status": "complete",
        "coverage_scope": "requested_inputs_only",
        "new_request_count": new_request_count,
        "cache_read_latency_s": cache_read_latency_s,
        "collection_wall_time_s": time.perf_counter() - started,
        "requested_molecules": len(smiles),
        "cache_hits": cache_hits,
        "new_molecules": len(missing),
        "artifact_hashes": sorted(found),
        "provider": client.report(),
    }
