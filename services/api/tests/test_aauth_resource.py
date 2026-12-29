"""AAUTH-13 (localAIStack#233): Resource role on RAG and evidence endpoints.

Covers:
- RFC 8032 pure-Python Ed25519 vectors & JOSE/JWK fail-closed hygiene (§3).
- Draft 00 discovery metadata (`GET /.well-known/aauth-resource.json`) + runtime
  verification policy (`GET`/`PUT /aauth/verification-policy`, §5.5).
- AAuth RFC 9421 + RFC 9530 `Content-Digest` + `Signature-Key` (`jwt`) verification
  on `/rag/evidence/*` (replacing `IFRS_EVIDENCE_TOKEN` Bearer for agent callers,
  with D5 default-off legacy Bearer when AAuth is configured) and on `/rag/*`
  (always fail-closed when AAuth headers are present; required when
  `RE_AAUTH_ENFORCE_RAG=true`).
"""

from __future__ import annotations

import hashlib
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from core import aauth_resource as ar
from core import collections
from core.domain_evidence import EDITION, EvidenceIndex
from routers import aauth as aauth_router
from routers import domain_evidence as evidence_routes


class _Embedder:
    def embed_documents(self, texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def embed_query(self, text):
        return [1.0, 0.0, 0.0]


def _make_evidence_index(tmp_path):
    root = tmp_path / "bundle"
    root.mkdir(exist_ok=True)
    (root / "documents").mkdir(exist_ok=True)
    text = "Synthetic IFRS accounting passage for AAuth verification tests."
    (root / "documents/a.md").write_text(text)
    digest = hashlib.sha256(text.encode()).hexdigest()
    item = dict(
        documentId="synthetic-standard",
        path="documents/a.md",
        proposedLogicalCollection="ifrs_smes_2025_standard",
        documentRole="standard_source",
        edition=EDITION,
        sectionId="01",
        authority="synthetic fixture",
        status="SYNTHETIC",
        sourceSHA256=digest,
        contentSHA256=digest,
        sourcePath="fixture",
    )
    (root / "ingestion-manifest.json").write_text(
        json.dumps(dict(totalDocuments=1, documents=[item]))
    )
    idx = EvidenceIndex(
        tmp_path / "state",
        QdrantClient(":memory:"),
        _Embedder(),
        "fixture-embedder",
        3,
        lambda client, name: collections.ensure(client, name, "fixture-embedder", 3),
    )
    idx.reconcile(root)
    return idx


def _mint_agent_jwt(
    ap_seed: bytes,
    agent_seed: bytes,
    *,
    iss: str,
    sub: str,
    now: int,
    ttl: int = 3600,
    parent_agent: str | None = None,
    jti: str = "jti-localai-1",
) -> str:
    payload: dict = {
        "iss": iss,
        "sub": sub,
        "cnf": {"jwk": ar.build_public_jwk(agent_seed)},
        "jti": jti,
        "iat": now,
        "exp": now + ttl,
    }
    if parent_agent is not None:
        payload["parent_agent"] = parent_agent
    return ar.sign_jws(ap_seed, payload, typ="aa-agent+jwt")


@pytest.fixture(autouse=True)
def _reset_verifier():
    ar.set_verifier(None)
    yield
    ar.set_verifier(None)


def test_rfc8032_pure_python_and_jose_hygiene():
    seed1 = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub1 = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    sig1 = bytes.fromhex(
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )
    assert ar._ed25519_public_from_seed_pure(seed1) == pub1
    assert ar._ed25519_sign_pure(seed1, b"") == sig1
    assert ar._ed25519_verify_pure(pub1, b"", sig1)
    flipped = bytes([sig1[0] ^ 1]) + sig1[1:]
    assert not ar._ed25519_verify_pure(pub1, b"", flipped)

    with pytest.raises(ValueError, match="private member"):
        ar.validate_public_jwk(
            {"kty": "OKP", "crv": "Ed25519", "x": ar.b64u_encode(pub1), "d": "x"}
        )
    with pytest.raises(ValueError, match="unsupported JWK alg"):
        ar.validate_public_jwk(
            {"kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "x": ar.b64u_encode(pub1)}
        )


def test_discovery_and_runtime_verification_policy():
    ap_seed = hashlib.sha256(b"localai-ap-1").digest()
    iss = "https://agents.realityengine.local"
    app = FastAPI()
    app.include_router(aauth_router.router)
    client = TestClient(app, base_url="https://localai.example")

    # Unconfigured metadata & policy fail closed with 503
    ar.set_verifier(ar.AAuthResourceVerifier())
    assert client.get("/.well-known/aauth-resource.json").status_code == 503
    assert client.get("/aauth/verification-policy").status_code == 503

    # Configured verifier
    policy_tok = "localai-policy-secret"
    ar.set_verifier(
        ar.AAuthResourceVerifier(
            resource_issuer="https://localai.example",
            trusted_issuers={iss: [ar.build_public_jwk(ap_seed)]},
            policy_token=policy_tok,
        )
    )
    meta_resp = client.get("/.well-known/aauth-resource.json")
    assert meta_resp.status_code == 200
    meta = meta_resp.json()
    assert meta == {
        "issuer": "https://localai.example",
        "signature_window": 60,
        "additional_signature_components": ["content-type", "content-digest"],
        "resource": "https://localai.example",
        "signing_algorithms_supported": ["Ed25519"],
        "signature_schemes_supported": ["jwt"],
    }

    # Policy auth & bounds
    assert client.get("/aauth/verification-policy").status_code == 401
    assert (
        client.get(
            "/aauth/verification-policy", headers={"Authorization": "Bearer wrong"}
        ).status_code
        == 403
    )
    auth = {"Authorization": f"Bearer {policy_tok}"}
    assert client.get("/aauth/verification-policy", headers=auth).json() == {
        "signatureWindowSeconds": 60,
        "requireNonce": False,
        "requireAlg": False,
    }
    # Invalid bounds keep active policy unchanged
    assert (
        client.put(
            "/aauth/verification-policy",
            headers=auth,
            json={"signatureWindowSeconds": 0},
        ).status_code
        == 400
    )
    assert (
        client.put(
            "/aauth/verification-policy",
            headers=auth,
            json={"signatureWindowSeconds": True},
        ).status_code
        == 400
    )
    assert (
        client.get("/aauth/verification-policy", headers=auth).json()["signatureWindowSeconds"]
        == 60
    )

    # Valid update reflects immediately in discovery without restart
    upd = client.put(
        "/aauth/verification-policy",
        headers=auth,
        json={"signatureWindowSeconds": 180, "requireNonce": True, "requireAlg": True},
    )
    assert upd.status_code == 200
    assert upd.json() == {
        "signatureWindowSeconds": 180,
        "requireNonce": True,
        "requireAlg": True,
    }
    assert client.get("/.well-known/aauth-resource.json").json()["signature_window"] == 180


def test_evidence_endpoints_aauth_replaces_bearer_for_agents(tmp_path, monkeypatch):
    idx = _make_evidence_index(tmp_path)
    monkeypatch.setattr(evidence_routes, "index", lambda: idx)
    monkeypatch.setenv("IFRS_EVIDENCE_TOKEN", "legacy-service-token")
    monkeypatch.delenv("AAUTH_ALLOW_LEGACY_BEARER_EVIDENCE", raising=False)

    ap_seed = hashlib.sha256(b"localai-ap-ev").digest()
    agent_seed = hashlib.sha256(b"localai-agent-ev").digest()
    clone_seed = hashlib.sha256(b"localai-clone-ev").digest()
    iss = "https://agents.realityengine.local"
    now = int(time.time())

    ar.set_verifier(
        ar.AAuthResourceVerifier(
            resource_issuer="https://localai.example",
            trusted_issuers={iss: [ar.build_public_jwk(ap_seed)]},
            now_fn=lambda: now,
        )
    )

    app = FastAPI()
    app.include_router(aauth_router.router)
    app.include_router(evidence_routes.router)
    client = TestClient(app, base_url="https://localai.example")

    req_payload = dict(
        domain="ifrs-accounting",
        documentRole="standard_source",
        edition=EDITION,
        question="accounting",
    )
    body_bytes = json.dumps(req_payload, separators=(",", ":")).encode("utf-8")

    # 1. With AAuth configured, legacy Bearer is OFF by default (D5)
    r_bearer = client.post(
        "/rag/evidence/retrieve",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer legacy-service-token",
        },
    )
    assert r_bearer.status_code == 401
    assert r_bearer.headers["signature-error"] == "error=invalid_signature"
    assert r_bearer.headers["aauth-requirement"] == "requirement=agent-token"

    # 2. Valid AAuth RFC 9421 signed agent succeeds WITHOUT IFRS_EVIDENCE_TOKEN
    monkeypatch.delenv("IFRS_EVIDENCE_TOKEN", raising=False)
    agent_jwt = _mint_agent_jwt(
        ap_seed,
        agent_seed,
        iss=iss,
        sub="aauth:ifrs-analyst@agents.realityengine.local",
        now=now,
    )
    hdrs = ar.sign_http_request(
        method="POST",
        url="https://localai.example/rag/evidence/retrieve",
        headers={"Content-Type": "application/json"},
        body=body_bytes,
        seed32=agent_seed,
        agent_jwt=agent_jwt,
        created=now,
        nonce="ev-nonce-1",
    )
    r_ok = client.post("/rag/evidence/retrieve", content=body_bytes, headers=hdrs)
    assert r_ok.status_code == 200
    assert r_ok.json()["engineWrites"] == 0

    # 3. Replay of same (sub, nonce) refused 401
    r_replay = client.post("/rag/evidence/retrieve", content=body_bytes, headers=hdrs)
    assert r_replay.status_code == 401
    assert r_replay.headers["signature-error"] == "error=invalid_signature"

    # 4. Wrong @authority refused 401
    wrong_auth_hdrs = ar.sign_http_request(
        method="POST",
        url="https://other.example/rag/evidence/retrieve",
        headers={"Content-Type": "application/json"},
        body=body_bytes,
        seed32=agent_seed,
        agent_jwt=agent_jwt,
        created=now,
        nonce="ev-nonce-2",
    )
    r_host = client.post("/rag/evidence/retrieve", content=body_bytes, headers=wrong_auth_hdrs)
    assert r_host.status_code == 401

    # 5. Tampered body fails Content-Digest 401
    tamper_hdrs = ar.sign_http_request(
        method="POST",
        url="https://localai.example/rag/evidence/retrieve",
        headers={"Content-Type": "application/json"},
        body=body_bytes,
        seed32=agent_seed,
        agent_jwt=agent_jwt,
        created=now,
        nonce="ev-nonce-3",
    )
    r_tamper = client.post(
        "/rag/evidence/retrieve", content=b'{"question":"tampered"}', headers=tamper_hdrs
    )
    assert r_tamper.status_code == 401

    # 6. Depth-1 clone sub-agent accepted on GET /rag/evidence/receipts/{id}
    interaction_id = r_ok.json()["interactionId"]
    clone_jwt = _mint_agent_jwt(
        ap_seed,
        clone_seed,
        iss=iss,
        sub="aauth:ifrs-analyst+step1@agents.realityengine.local",
        parent_agent="aauth:ifrs-analyst@agents.realityengine.local",
        now=now,
        jti="jti-clone-1",
    )
    get_hdrs = ar.sign_http_request(
        method="GET",
        url=f"https://localai.example/rag/evidence/receipts/{interaction_id}",
        seed32=clone_seed,
        agent_jwt=clone_jwt,
        created=now,
        nonce="ev-nonce-4",
    )
    r_receipt = client.get(f"/rag/evidence/receipts/{interaction_id}", headers=get_hdrs)
    assert r_receipt.status_code == 200
    assert r_receipt.json()["interactionId"] == interaction_id

    # 7. Explicit Phase C opt-in restores legacy Bearer, but invalid AAuth headers STILL fail closed
    monkeypatch.setenv("IFRS_EVIDENCE_TOKEN", "legacy-service-token")
    monkeypatch.setenv("AAUTH_ALLOW_LEGACY_BEARER_EVIDENCE", "true")
    r_optin = client.post(
        "/rag/evidence/retrieve",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer legacy-service-token",
        },
    )
    assert r_optin.status_code == 200

    r_bad_aauth = client.post(
        "/rag/evidence/retrieve",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer legacy-service-token",
            "Signature-Key": 'sig=hwk;kty="OKP"',
        },
    )
    assert r_bad_aauth.status_code == 401
    assert r_bad_aauth.headers["signature-error"] == "error=unsupported_scheme"


def test_rag_routes_enforce_aauth_when_enabled_or_headers_present(monkeypatch):
    pytest.importorskip("langchain_core")
    from graphs import rag_graph
    from routers import rag

    class _Doc:
        def __init__(self, source):
            self.metadata = {"source": source}

    monkeypatch.setattr(
        rag_graph,
        "retrieve",
        lambda state: {"documents": [_Doc("a.md")]},
    )
    ap_seed = hashlib.sha256(b"localai-ap-rag").digest()
    agent_seed = hashlib.sha256(b"localai-agent-rag").digest()
    iss = "https://agents.realityengine.local"
    now = int(time.time())
    ar.set_verifier(
        ar.AAuthResourceVerifier(
            resource_issuer="https://localai.example",
            trusted_issuers={iss: [ar.build_public_jwk(ap_seed)]},
            now_fn=lambda: now,
        )
    )

    app = FastAPI()
    app.include_router(rag.router)
    client = TestClient(app, base_url="https://localai.example")

    body = json.dumps({"question": "sleep"}, separators=(",", ":")).encode("utf-8")

    # Default RE_AAUTH_ENFORCE_RAG=false: unsigned passes, invalid AAuth header fails closed 401
    monkeypatch.delenv("RE_AAUTH_ENFORCE_RAG", raising=False)
    assert (
        client.post(
            "/rag/retrieve", content=body, headers={"Content-Type": "application/json"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/rag/retrieve",
            content=body,
            headers={"Content-Type": "application/json", "Signature-Key": "sig=jwt"},
        ).status_code
        == 401
    )

    # With RE_AAUTH_ENFORCE_RAG=true: unsigned & Bearer refused 401; signed agent succeeds 200
    monkeypatch.setenv("RE_AAUTH_ENFORCE_RAG", "true")
    r_unauth = client.post(
        "/rag/retrieve",
        content=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer some-token"},
    )
    assert r_unauth.status_code == 401
    assert r_unauth.headers["aauth-requirement"] == "requirement=agent-token"

    agent_jwt = _mint_agent_jwt(
        ap_seed,
        agent_seed,
        iss=iss,
        sub="aauth:rag-agent@agents.realityengine.local",
        now=now,
    )
    hdrs = ar.sign_http_request(
        method="POST",
        url="https://localai.example/rag/retrieve",
        headers={"Content-Type": "application/json"},
        body=body,
        seed32=agent_seed,
        agent_jwt=agent_jwt,
        created=now,
        nonce="rag-nonce-1",
    )
    r_ok = client.post("/rag/retrieve", content=body, headers=hdrs)
    assert r_ok.status_code == 200
    assert r_ok.json() == {"doc_count": 1, "sources": ["a.md"]}
