"""AAuth draft 00 Resource Role for localAIStack RAG & evidence endpoints (AAUTH-13, #233).

Implements `docs/AAUTH_PROFILE.md` §3, §5.2 and §5.5 with zero additional third-party
dependencies (stdlib RFC 8032 Ed25519 with optional `cryptography` fast path; lane mTLS
via `core.lane_tls.httpx_verify()`):

- RFC 9421 HTTP Message Signatures + RFC 9530 `Content-Digest` (`sha-256`) +
  OpenID Signature Keys 1.0 (`Signature-Key: sig=jwt; jwt="<aa-agent+jwt>"`).
- Strict JOSE / JWK hygiene: `Ed25519` only (refuses `none`, `HS*`, `EdDSA`,
  `ES256`, missing `alg`, private `d`, `kty`/`crv` mismatch, TTL > 24 h, depth-2 clones).
- `@authority` binding to configured `RE_AAUTH_RESOURCE_ISSUER` + `RE_AAUTH_RESOURCE_AUTHORITIES`.
- `(sub, nonce)` replay deduplication over `2 × signatureWindowSeconds`.
- Draft 00 discovery metadata (`GET /.well-known/aauth-resource.json`) + runtime
  verification policy (`GET`/`PUT /aauth/verification-policy`, `[1, 3600]` bounds,
  operator auth via `RE_AAUTH_POLICY_TOKEN_FILE` / `RE_AAUTH_POLICY_TOKEN`).

Claims stay "conformant to AAuth draft 00 (self-tested)".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException, Request

from core import lane_tls

ALLOWED_ALG = "Ed25519"
ALLOWED_SIG_ALG = "ed25519"
MAX_TOKEN_TTL_SECONDS = 86400
DEFAULT_SIGNATURE_WINDOW_SECONDS = 60
MIN_SIGNATURE_WINDOW_SECONDS = 1
MAX_SIGNATURE_WINDOW_SECONDS = 3600

_AGENT_ID_RE = re.compile(
    r"^aauth:[A-Za-z0-9._~+-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}(?::[0-9]{1,5})?$"
)
_B64U_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_SF_KEY_RE = re.compile(r"^[a-z*][a-z0-9_.*-]*$")
_SF_TOKEN_RE = re.compile(r"^[A-Za-z*][A-Za-z0-9:!#$%&'*+\-.^_`|~/]*$")
_FORBIDDEN_JWS_ALGS = frozenset({"none", "HS256", "HS384", "HS512", "EdDSA"})

# ── Pure-Python RFC 8032 Ed25519 ──────────────────────────────────────────────

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    y2 = (y * y) % _P
    num = (y2 - 1) % _P
    den = (_D * y2 + 1) % _P
    x2 = (num * pow(den, _P - 2, _P)) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _I) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = _recover_x(_BY, 0)
assert _BX is not None
_B = (_BX, _BY, 1, (_BX * _BY) % _P)
_ID = (0, 1, 1, 0)


def _point_add(
    p1: tuple[int, int, int, int],
    p2: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * t1 * t2 * _D) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _scalar_mult(s: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    res = _ID
    addend = pt
    while s > 0:
        if s & 1:
            res = _point_add(res, addend)
        addend = _point_add(addend, addend)
        s >>= 1
    return res


def _point_eq(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _encode_point(pt: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = pt
    zi = pow(z, _P - 2, _P)
    x = (x * zi) % _P
    y = (y * zi) % _P
    b = bytearray(y.to_bytes(32, "little"))
    b[31] |= (x & 1) << 7
    return bytes(b)


def _decode_point(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    sign = (raw[31] >> 7) & 1
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _ed25519_public_from_seed_pure(seed32: bytes) -> bytes:
    if len(seed32) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed32).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return _encode_point(_scalar_mult(a, _B))


def _ed25519_sign_pure(seed32: bytes, message: bytes) -> bytes:
    if len(seed32) != 32:
        raise ValueError("Ed25519 seed must be 32 bytes")
    h = hashlib.sha512(seed32).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = h[32:]
    pub = _encode_point(_scalar_mult(a, _B))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_enc = _encode_point(_scalar_mult(r, _B))
    k = int.from_bytes(hashlib.sha512(r_enc + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return r_enc + s.to_bytes(32, "little")


def _ed25519_verify_pure(pub32: bytes, message: bytes, sig64: bytes) -> bool:
    if len(pub32) != 32 or len(sig64) != 64:
        return False
    a_pt = _decode_point(pub32)
    r_pt = _decode_point(sig64[:32])
    if a_pt is None or r_pt is None:
        return False
    s = int.from_bytes(sig64[32:], "little")
    if s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(sig64[:32] + pub32 + message).digest(), "little") % _L
    lhs = _scalar_mult((8 * s) % _L, _B)
    rhs = _point_add(_scalar_mult(8, r_pt), _scalar_mult((8 * k) % _L, a_pt))
    return _point_eq(lhs, rhs)


try:
    from cryptography.exceptions import (  # type: ignore[import-not-found]
        InvalidSignature as _CryptoInvalidSig,
    )
    from cryptography.hazmat.primitives import (  # type: ignore[import-not-found]
        serialization as _crypto_ser,
    )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # type: ignore[import-not-found]
        Ed25519PrivateKey as _CryptoEd25519PrivateKey,
    )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # type: ignore[import-not-found]
        Ed25519PublicKey as _CryptoEd25519PublicKey,
    )

    _HAS_CRYPTOGRAPHY = True
except Exception:
    _HAS_CRYPTOGRAPHY = False


def ed25519_public_from_seed(seed32: bytes) -> bytes:
    if _HAS_CRYPTOGRAPHY:
        priv = _CryptoEd25519PrivateKey.from_private_bytes(seed32)
        return priv.public_key().public_bytes(
            _crypto_ser.Encoding.Raw, _crypto_ser.PublicFormat.Raw
        )
    return _ed25519_public_from_seed_pure(seed32)


def ed25519_sign(seed32: bytes, message: bytes) -> bytes:
    if _HAS_CRYPTOGRAPHY:
        return _CryptoEd25519PrivateKey.from_private_bytes(seed32).sign(message)
    return _ed25519_sign_pure(seed32, message)


def ed25519_verify(pub32: bytes, message: bytes, sig64: bytes) -> bool:
    if len(pub32) != 32 or len(sig64) != 64:
        return False
    if _HAS_CRYPTOGRAPHY:
        try:
            _CryptoEd25519PublicKey.from_public_bytes(pub32).verify(sig64, message)
            return True
        except _CryptoInvalidSig, ValueError:
            return False
    return _ed25519_verify_pure(pub32, message, sig64)


# ── Base64url, JWK & JWS helpers ──────────────────────────────────────────────


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_decode_strict(text: str) -> bytes:
    if not isinstance(text, str) or not text or "=" in text or not _B64U_RE.match(text):
        raise ValueError("malformed base64url")
    if len(text) % 4 == 1:
        raise ValueError("invalid base64url length")
    padded = text + "=" * ((4 - len(text) % 4) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    if b64u_encode(raw) != text:
        raise ValueError("non-canonical base64url")
    return raw


def jwk_thumbprint(jwk: Mapping[str, Any]) -> str:
    kty = jwk.get("kty")
    if kty == "OKP":
        canon = json.dumps(
            {"crv": jwk["crv"], "kty": "OKP", "x": jwk["x"]},
            separators=(",", ":"),
            sort_keys=True,
        )
    else:
        raise ValueError(f"unsupported JWK kty: {kty!r}")
    return b64u_encode(hashlib.sha256(canon.encode("utf-8")).digest())


def validate_public_jwk(jwk: Any, *, require_alg: bool = False) -> tuple[dict[str, Any], bytes]:
    if not isinstance(jwk, dict):
        raise ValueError("JWK must be an object")
    if "d" in jwk:
        raise ValueError("public JWK must not contain private member d")
    kty = jwk.get("kty")
    crv = jwk.get("crv")
    if kty != "OKP" or crv != "Ed25519":
        raise ValueError(f"unsupported JWK kty/crv: {kty!r}/{crv!r}")
    alg = jwk.get("alg")
    if alg is not None:
        if alg != ALLOWED_ALG:
            raise ValueError(f"unsupported JWK alg: {alg!r}")
    elif require_alg:
        raise ValueError("JWK missing required alg")
    use = jwk.get("use")
    if use is not None and use != "sig":
        raise ValueError(f"invalid JWK use: {use!r}")
    x_val = jwk.get("x")
    if not isinstance(x_val, str):
        raise ValueError("JWK missing x")
    pub32 = b64u_decode_strict(x_val)
    if len(pub32) != 32 or _decode_point(pub32) is None:
        raise ValueError("invalid Ed25519 public key")
    return dict(jwk), pub32


def build_public_jwk(seed32: bytes, *, kid: str | None = None) -> dict[str, Any]:
    pub32 = ed25519_public_from_seed(seed32)
    jwk: dict[str, Any] = {
        "kty": "OKP",
        "crv": "Ed25519",
        "alg": ALLOWED_ALG,
        "use": "sig",
        "x": b64u_encode(pub32),
    }
    jwk["kid"] = kid or jwk_thumbprint(jwk)
    return jwk


def sign_jws(
    seed32: bytes,
    payload: Mapping[str, Any],
    *,
    typ: str,
    kid: str | None = None,
) -> str:
    pub_jwk = build_public_jwk(seed32, kid=kid)
    header = {"alg": ALLOWED_ALG, "typ": typ, "kid": pub_jwk["kid"]}
    h_b64 = b64u_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p_b64 = b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h_b64}.{p_b64}".encode("ascii")
    sig = ed25519_sign(seed32, signing_input)
    return f"{h_b64}.{p_b64}.{b64u_encode(sig)}"


def decode_jws_parts(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    if not isinstance(token, str):
        raise ValueError("token must be a string")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("compact JWS must have 3 segments")
    header = json.loads(b64u_decode_strict(parts[0]).decode("utf-8"))
    payload = json.loads(b64u_decode_strict(parts[1]).decode("utf-8"))
    sig = b64u_decode_strict(parts[2])
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise ValueError("JWS header and payload must be JSON objects")
    return header, payload, sig, f"{parts[0]}.{parts[1]}".encode("ascii")


# ── RFC 8941 / 9421 / 9530 / Signature Keys 1.0 helpers ───────────────────────


def format_signature_error(
    code: str, required_input: list[str] | tuple[str, ...] | None = None
) -> str:
    out = f"error={code}"
    if required_input:
        comps = " ".join(f'"{c}"' for c in required_input)
        out += f", required_input=({comps})"
    return out


def format_aauth_requirement(
    requirement: str = "agent-token",
    params: Mapping[str, str] | None = None,
) -> str:
    out = f"requirement={requirement}"
    if params:
        for k, v in params.items():
            escaped = str(v).replace("\\", "\\\\").replace('"', '\\"')
            out += f'; {k}="{escaped}"'
    return out


def compute_content_digest(body: bytes) -> str:
    return f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode('ascii')}:"


def verify_content_digest(header_value: str, body: bytes) -> bool:
    if not isinstance(header_value, str) or not header_value.strip():
        return False
    expected = hashlib.sha256(body).digest()
    for part in header_value.split(","):
        p = part.strip()
        if p.startswith("sha-256=:") and p.endswith(":"):
            try:
                got = base64.b64decode(p[len("sha-256=:") : -1].encode("ascii"), validate=True)
            except Exception:
                return False
            if hmac.compare_digest(got, expected):
                return True
    return False


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    in_bytes = False
    paren_depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quotes:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                i += 1
                buf.append(text[i])
            elif ch == '"':
                in_quotes = False
        elif in_bytes:
            buf.append(ch)
            if ch == ":":
                in_bytes = False
        else:
            if ch == '"':
                in_quotes = True
                buf.append(ch)
            elif ch == ":":
                in_bytes = True
                buf.append(ch)
            elif ch == "(":
                paren_depth += 1
                buf.append(ch)
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
                buf.append(ch)
            elif ch == "," and paren_depth == 0:
                parts.append("".join(buf).strip())
                buf = []
            else:
                buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _parse_sf_params(param_str: str) -> dict[str, Any]:
    params: dict[str, Any] = {}
    i = 0
    n = len(param_str)

    def skip_ws() -> None:
        nonlocal i
        while i < n and param_str[i] in (" ", "\t"):
            i += 1

    while i < n:
        skip_ws()
        if i >= n:
            break
        if param_str[i] != ";":
            raise ValueError(f"expected ';' at pos {i}")
        i += 1
        skip_ws()
        k_start = i
        while i < n and param_str[i] not in ("=", ";", " ", "\t"):
            i += 1
        key = param_str[k_start:i]
        if not _SF_KEY_RE.match(key):
            raise ValueError(f"invalid parameter key {key!r}")
        if i >= n or param_str[i] != "=":
            params[key] = True
            continue
        i += 1
        if i >= n:
            raise ValueError(f"missing value for {key!r}")
        ch = param_str[i]
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n and param_str[i] != '"':
                if param_str[i] == "\\":
                    i += 1
                    if i >= n:
                        raise ValueError("dangling escape")
                buf.append(param_str[i])
                i += 1
            if i >= n or param_str[i] != '"':
                raise ValueError("unterminated string")
            i += 1
            params[key] = "".join(buf)
        elif ch == "?":
            if i + 1 >= n or param_str[i + 1] not in ("0", "1"):
                raise ValueError("invalid boolean")
            params[key] = param_str[i + 1] == "1"
            i += 2
        elif ch == "-" or ch.isdigit():
            v_start = i
            if ch == "-":
                i += 1
            while i < n and param_str[i].isdigit():
                i += 1
            if i < n and param_str[i] == ".":
                raise ValueError("decimals not supported")
            params[key] = int(param_str[v_start:i])
        else:
            v_start = i
            while i < n and param_str[i] not in (";", " ", "\t"):
                i += 1
            tok = param_str[v_start:i]
            if not _SF_TOKEN_RE.match(tok):
                raise ValueError(f"invalid token {tok!r}")
            params[key] = tok
    return params


class AAuthResourceError(ValueError):
    """Fail-closed AAuth verification or policy error."""

    def __init__(
        self,
        code: str,
        message: str | None = None,
        *,
        status_code: int = 401,
        required_input: list[str] | tuple[str, ...] | None = None,
        requirement: str = "agent-token",
    ) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)
        self.required_input = list(required_input) if required_input else None
        self.requirement = requirement

    def challenge_headers(self) -> dict[str, str]:
        return {
            "Signature-Error": format_signature_error(self.code, self.required_input),
            "AAuth-Requirement": format_aauth_requirement(self.requirement),
            "Accept-Signature-Scheme": "jwt",
            "Accept-Signature-Alg": ALLOWED_ALG,
        }


@dataclass(frozen=True)
class VerifiedAgentIdentity:
    sub: str
    iss: str
    parent_agent: str | None
    jti: str
    cnf_kid: str
    exp: int
    nonce: str | None


def parse_signature_key_header(
    header_value: str, *, label: str = "sig"
) -> tuple[str, dict[str, Any]]:
    if not isinstance(header_value, str) or not header_value.strip():
        raise AAuthResourceError("invalid_signature", "missing Signature-Key header")
    found: dict[str, tuple[str, dict[str, Any]]] = {}
    for entry in _split_top_level_commas(header_value):
        eq = entry.find("=")
        if eq <= 0:
            raise AAuthResourceError("invalid_signature", "malformed Signature-Key entry")
        k = entry[:eq].strip()
        rest = entry[eq + 1 :].strip()
        if not _SF_KEY_RE.match(k) or not rest or rest[0] == '"':
            raise AAuthResourceError("invalid_signature", "invalid Signature-Key syntax")
        semi = rest.find(";")
        scheme_tok = rest.strip() if semi == -1 else rest[:semi].strip()
        param_part = "" if semi == -1 else rest[semi:]
        if not _SF_TOKEN_RE.match(scheme_tok):
            raise AAuthResourceError("invalid_signature", "invalid Signature-Key scheme token")
        try:
            params = _parse_sf_params(param_part) if param_part else {}
        except ValueError as exc:
            raise AAuthResourceError(
                "invalid_signature", f"bad Signature-Key params: {exc}"
            ) from exc
        found[k] = (scheme_tok, params)
    if label not in found:
        raise AAuthResourceError("invalid_signature", f"Signature-Key missing label {label!r}")
    scheme, params = found[label]
    if scheme != "jwt":
        raise AAuthResourceError("unsupported_scheme", f"unsupported scheme {scheme!r}")
    jwt_val = params.get("jwt")
    if not isinstance(jwt_val, str) or not jwt_val:
        raise AAuthResourceError("invalid_signature", "Signature-Key jwt scheme requires jwt param")
    return scheme, params


def parse_signature_input(
    header_value: str, *, label: str = "sig"
) -> tuple[list[str], dict[str, Any], str]:
    if not isinstance(header_value, str) or not header_value.strip():
        raise AAuthResourceError("invalid_signature", "missing Signature-Input header")
    for entry in _split_top_level_commas(header_value):
        eq = entry.find("=")
        if eq <= 0 or entry[:eq].strip() != label:
            continue
        rest = entry[eq + 1 :].strip()
        if not rest.startswith("("):
            raise AAuthResourceError("invalid_signature", "Signature-Input must be an inner list")
        close = rest.find(")")
        if close < 0:
            raise AAuthResourceError("invalid_signature", "unterminated Signature-Input list")
        inner = rest[1:close]
        param_part = rest[close + 1 :]
        components: list[str] = []
        i = 0
        n = len(inner)
        while i < n:
            while i < n and inner[i] in (" ", "\t"):
                i += 1
            if i >= n:
                break
            if inner[i] != '"':
                raise AAuthResourceError("invalid_signature", "component must be quoted")
            i += 1
            buf: list[str] = []
            while i < n and inner[i] != '"':
                if inner[i] == "\\" and i + 1 < n:
                    i += 1
                buf.append(inner[i])
                i += 1
            if i >= n or inner[i] != '"':
                raise AAuthResourceError("invalid_signature", "unterminated component")
            i += 1
            if i < n and inner[i] == ";":
                raise AAuthResourceError("invalid_input", "component parameters not supported")
            components.append("".join(buf))
        try:
            params = _parse_sf_params(param_part) if param_part.strip() else {}
        except ValueError as exc:
            raise AAuthResourceError(
                "invalid_signature", f"bad Signature-Input params: {exc}"
            ) from exc
        return components, params, rest
    raise AAuthResourceError("invalid_signature", f"Signature-Input missing label {label!r}")


def parse_signature_header(header_value: str, *, label: str = "sig") -> bytes:
    if not isinstance(header_value, str) or not header_value.strip():
        raise AAuthResourceError("invalid_signature", "missing Signature header")
    for entry in _split_top_level_commas(header_value):
        eq = entry.find("=")
        if eq <= 0 or entry[:eq].strip() != label:
            continue
        rest = entry[eq + 1 :].strip()
        if not (rest.startswith(":") and rest.endswith(":") and len(rest) >= 2):
            raise AAuthResourceError("invalid_signature", "Signature must be SF Byte Sequence")
        try:
            return base64.b64decode(rest[1:-1].encode("ascii"), validate=True)
        except Exception as exc:
            raise AAuthResourceError(
                "invalid_signature", f"invalid Signature base64: {exc}"
            ) from exc
    raise AAuthResourceError("invalid_signature", f"Signature missing label {label!r}")


def derive_authority(url_or_host: str) -> str:
    s = str(url_or_host or "").strip()
    if not s:
        return ""
    parsed = urllib.parse.urlsplit(s if "://" in s else f"https://{s}")
    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parsed.port
    scheme = (parsed.scheme or "https").lower()
    if port is None or (scheme == "https" and port == 443):
        return host
    return f"{host}:{port}"


def build_signature_base(
    *,
    method: str,
    authority: str,
    path: str,
    query: str,
    headers: Mapping[str, str],
    components: list[str],
    sig_params_raw: str,
) -> bytes:
    lower = {k.lower(): v for k, v in headers.items()}
    lines: list[str] = []
    seen: set[str] = set()
    for comp in components:
        if comp in seen:
            raise AAuthResourceError("invalid_input", f"duplicate component {comp!r}")
        seen.add(comp)
        if comp == "@method":
            val = method.upper()
        elif comp == "@authority":
            val = authority
        elif comp == "@path":
            val = path or "/"
        elif comp == "@query":
            val = f"?{query}" if query else "?"
        elif comp.startswith("@"):
            raise AAuthResourceError("invalid_input", f"unsupported derived component {comp!r}")
        else:
            if comp != comp.lower():
                raise AAuthResourceError(
                    "invalid_input", f"header component must be lowercase: {comp!r}"
                )
            if comp not in lower:
                raise AAuthResourceError("invalid_input", f"covered header {comp!r} absent")
            val = lower[comp].strip()
        lines.append(f'"{comp}": {val}')
    lines.append(f'"@signature-params": {sig_params_raw}')
    return "\n".join(lines).encode("utf-8")


def sign_http_request(
    *,
    method: str,
    url: str,
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
    seed32: bytes,
    agent_jwt: str,
    created: int | None = None,
    nonce: str | None = None,
    include_alg: bool = True,
) -> dict[str, str]:
    """Produce RFC 9421 + RFC 9530 + Signature-Key headers for an outbound agent request."""
    parsed = urllib.parse.urlsplit(url)
    authority = derive_authority(url)
    path = parsed.path or "/"
    query = parsed.query
    out: dict[str, str] = dict(headers or {})
    if "host" not in {k.lower() for k in out}:
        out["Host"] = authority
    out["Signature-Key"] = f'sig=jwt; jwt="{agent_jwt}"'
    components = ["@method", "@authority", "@path", "signature-key"]
    if query:
        components.append("@query")
    if body:
        out["Content-Digest"] = compute_content_digest(body)
        components.append("content-digest")
        if "content-type" in {k.lower() for k in out}:
            components.append("content-type")
    ts = int(time.time()) if created is None else int(created)
    comp_list = " ".join(f'"{c}"' for c in components)
    param_parts = [f"created={ts}"]
    if nonce is not None:
        escaped_nonce = nonce.replace("\\", "\\\\").replace('"', '\\"')
        param_parts.append(f'nonce="{escaped_nonce}"')
    if include_alg:
        param_parts.append(f'alg="{ALLOWED_SIG_ALG}"')
    sig_params_raw = f"({comp_list});" + ";".join(param_parts)
    sig_base = build_signature_base(
        method=method,
        authority=authority,
        path=path,
        query=query,
        headers=out,
        components=components,
        sig_params_raw=sig_params_raw,
    )
    sig = ed25519_sign(seed32, sig_base)
    out["Signature-Input"] = f"sig={sig_params_raw}"
    out["Signature"] = f"sig=:{base64.b64encode(sig).decode('ascii')}:"
    return out


# ── Resource Verifier & Policy State ──────────────────────────────────────────


def _parse_window_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    val = int(raw)
    if val < MIN_SIGNATURE_WINDOW_SECONDS or val > MAX_SIGNATURE_WINDOW_SECONDS:
        raise ValueError(
            f"{name} out of range [{MIN_SIGNATURE_WINDOW_SECONDS}, {MAX_SIGNATURE_WINDOW_SECONDS}]"
        )
    return val


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid boolean {name}: {raw!r}")


def _resolve_https_url(url: str | None, label: str) -> str | None:
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return None
    if not raw.startswith("https://"):
        raise ValueError(f"{label} must use https://: {raw!r}")
    return raw


def _load_policy_token() -> str | None:
    fpath = os.environ.get("RE_AAUTH_POLICY_TOKEN_FILE", "").strip()
    if fpath:
        p = Path(fpath)
        if p.is_file():
            val = p.read_text(encoding="utf-8").strip()
            if val:
                return val
    direct = os.environ.get("RE_AAUTH_POLICY_TOKEN", "").strip()
    return direct or None


def is_valid_agent_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_AGENT_ID_RE.match(value))


def _check_sub_agent_derivation(sub: str, parent_agent: str) -> bool:
    if not is_valid_agent_id(sub) or not is_valid_agent_id(parent_agent):
        return False
    sub_local, sub_domain = sub[len("aauth:") :].rsplit("@", 1)
    parent_local, parent_domain = parent_agent[len("aauth:") :].rsplit("@", 1)
    if sub_domain.lower() != parent_domain.lower() or "+" in parent_local:
        return False
    prefix = f"{parent_local}+"
    if not sub_local.startswith(prefix):
        return False
    disc = sub_local[len(prefix) :]
    return bool(disc) and "+" not in disc


class AAuthResourceVerifier:
    """AAuth draft 00 resource verifier for localAIStack (AAUTH-13, #233)."""

    def __init__(
        self,
        *,
        resource_issuer: str | None = None,
        accepted_authorities: list[str] | tuple[str, ...] | set[str] | None = None,
        trusted_issuers: Mapping[str, list[dict[str, Any]]] | None = None,
        jwks_resolver: Callable[[str, str], list[dict[str, Any]] | None] | None = None,
        policy_token: str | None = None,
        signature_window_seconds: int | None = None,
        require_nonce: bool | None = None,
        require_alg: bool | None = None,
        now_fn: Callable[[], int] | None = None,
    ) -> None:
        self.resource_issuer = _resolve_https_url(resource_issuer, "RE_AAUTH_RESOURCE_ISSUER")
        self._allowed_authorities: set[str] = set()
        if self.resource_issuer:
            auth = derive_authority(self.resource_issuer)
            if auth:
                self._allowed_authorities.add(auth)
        for part in os.environ.get("RE_AAUTH_RESOURCE_AUTHORITIES", "").split(","):
            auth = derive_authority(part)
            if auth:
                self._allowed_authorities.add(auth)
        for part in accepted_authorities or ():
            auth = derive_authority(part)
            if auth:
                self._allowed_authorities.add(auth)
        self._trusted: dict[str, list[dict[str, Any]]] = {
            k.rstrip("/"): list(v) for k, v in (trusted_issuers or {}).items()
        }
        self._jwks_resolver = jwks_resolver
        self._policy_token = (policy_token or "").strip() or None
        self._now = now_fn or (lambda: int(time.time()))
        win = (
            _parse_window_env("RE_AAUTH_SIGNATURE_WINDOW_SECONDS", DEFAULT_SIGNATURE_WINDOW_SECONDS)
            if signature_window_seconds is None
            else int(signature_window_seconds)
        )
        if win < MIN_SIGNATURE_WINDOW_SECONDS or win > MAX_SIGNATURE_WINDOW_SECONDS:
            raise ValueError(
                f"signatureWindowSeconds must be in [{MIN_SIGNATURE_WINDOW_SECONDS}, {MAX_SIGNATURE_WINDOW_SECONDS}]"
            )
        self._window = win
        self._require_nonce = (
            _parse_bool_env("RE_AAUTH_REQUIRE_NONCE", False)
            if require_nonce is None
            else bool(require_nonce)
        )
        self._require_alg = (
            _parse_bool_env("RE_AAUTH_REQUIRE_ALG", False)
            if require_alg is None
            else bool(require_alg)
        )
        self._seen_nonces: dict[str, int] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.resource_issuer and (self._trusted or self._jwks_resolver))

    @classmethod
    def from_env(cls) -> AAuthResourceVerifier:
        issuer = os.environ.get("RE_AAUTH_RESOURCE_ISSUER", "").strip() or None
        trusted: dict[str, list[dict[str, Any]]] = {}
        raw_file = os.environ.get("RE_AAUTH_TRUSTED_JWKS_FILE", "").strip()
        if raw_file and Path(raw_file).is_file():
            doc = json.loads(Path(raw_file).read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                for iss, entry in doc.items():
                    keys = entry.get("keys") if isinstance(entry, dict) else entry
                    if isinstance(keys, list):
                        trusted[iss.rstrip("/")] = keys
        prov_iss = _resolve_https_url(
            os.environ.get("RE_AAUTH_PROVIDER_ISSUER"), "RE_AAUTH_PROVIDER_ISSUER"
        )
        prov_jwks = _resolve_https_url(
            os.environ.get("RE_AAUTH_PROVIDER_JWKS_URL"), "RE_AAUTH_PROVIDER_JWKS_URL"
        )
        if prov_iss and prov_iss not in trusted:
            trusted[prov_iss] = []

        resolver: Callable[[str, str], list[dict[str, Any]] | None] | None = None
        if prov_iss:
            jwks_target = prov_jwks or f"{prov_iss}/.well-known/aauth-jwks.json"

            def _fetch_jwks(iss: str, _kid: str) -> list[dict[str, Any]] | None:
                if iss.rstrip("/") != prov_iss:
                    return None
                try:
                    with httpx.Client(verify=lane_tls.httpx_verify(), timeout=5.0) as client:
                        resp = client.get(jwks_target)
                        resp.raise_for_status()
                        data = resp.json()
                except Exception:
                    return None
                keys = data.get("keys") if isinstance(data, dict) else None
                return keys if isinstance(keys, list) else None

            resolver = _fetch_jwks

        return cls(
            resource_issuer=issuer,
            trusted_issuers=trusted,
            jwks_resolver=resolver,
            policy_token=_load_policy_token(),
        )

    def get_policy(self) -> dict[str, Any]:
        return {
            "signatureWindowSeconds": self._window,
            "requireNonce": self._require_nonce,
            "requireAlg": self._require_alg,
        }

    def set_policy(self, patch: Any) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise AAuthResourceError(
                "invalid_input", "policy must be a JSON object", status_code=400
            )
        next_window = self._window
        next_nonce = self._require_nonce
        next_alg = self._require_alg
        if "signatureWindowSeconds" in patch:
            raw_w = patch["signatureWindowSeconds"]
            if isinstance(raw_w, bool) or not isinstance(raw_w, int):
                raise AAuthResourceError(
                    "invalid_input", "signatureWindowSeconds must be an integer", status_code=400
                )
            if raw_w < MIN_SIGNATURE_WINDOW_SECONDS or raw_w > MAX_SIGNATURE_WINDOW_SECONDS:
                raise AAuthResourceError(
                    "invalid_input",
                    f"signatureWindowSeconds must be in [{MIN_SIGNATURE_WINDOW_SECONDS}, {MAX_SIGNATURE_WINDOW_SECONDS}]",
                    status_code=400,
                )
            next_window = raw_w
        if "requireNonce" in patch:
            if not isinstance(patch["requireNonce"], bool):
                raise AAuthResourceError(
                    "invalid_input", "requireNonce must be a boolean", status_code=400
                )
            next_nonce = patch["requireNonce"]
        if "requireAlg" in patch:
            if not isinstance(patch["requireAlg"], bool):
                raise AAuthResourceError(
                    "invalid_input", "requireAlg must be a boolean", status_code=400
                )
            next_alg = patch["requireAlg"]
        self._window = next_window
        self._require_nonce = next_nonce
        self._require_alg = next_alg
        return self.get_policy()

    def authorize_policy_request(self, authorization: str) -> None:
        token = self._policy_token or _load_policy_token()
        if not token:
            raise AAuthResourceError(
                "policy_unconfigured",
                "RE_AAUTH_POLICY_TOKEN is not configured",
                status_code=503,
            )
        auth = (authorization or "").strip()
        if not auth:
            raise AAuthResourceError(
                "unauthorized", "missing Authorization header", status_code=401
            )
        if not auth.startswith("Bearer "):
            raise AAuthResourceError(
                "unauthorized", "Authorization must use Bearer scheme", status_code=401
            )
        if not hmac.compare_digest(auth[len("Bearer ") :].strip(), token):
            raise AAuthResourceError("forbidden", "invalid operator policy token", status_code=403)

    def resource_metadata(self) -> dict[str, Any]:
        if not self.resource_issuer:
            raise AAuthResourceError(
                "metadata_unconfigured",
                "RE_AAUTH_RESOURCE_ISSUER is not configured",
                status_code=503,
            )
        return {
            "issuer": self.resource_issuer,
            "signature_window": self._window,
            "additional_signature_components": ["content-type", "content-digest"],
            "resource": self.resource_issuer,
            "signing_algorithms_supported": [ALLOWED_ALG],
            "signature_schemes_supported": ["jwt"],
        }

    def _prune_and_record_nonce(self, scope: str, nonce: str, now: int) -> None:
        ttl = 2 * self._window
        for k in [k for k, exp_ts in self._seen_nonces.items() if exp_ts <= now]:
            del self._seen_nonces[k]
        key = f"{scope}\x00{nonce}"
        if key in self._seen_nonces:
            raise AAuthResourceError("invalid_signature", "replayed signature nonce")
        self._seen_nonces[key] = now + ttl

    def _resolve_issuer_jwk(self, iss: str, kid: str) -> bytes:
        norm = iss.rstrip("/")
        if norm not in self._trusted:
            raise AAuthResourceError("issuer_mismatch", f"untrusted issuer {norm!r}")
        for cand in self._trusted[norm]:
            if cand.get("kid") == kid:
                try:
                    _, pub32 = validate_public_jwk(cand)
                except ValueError as exc:
                    raise AAuthResourceError(
                        "invalid_signature", f"invalid issuer JWK: {exc}"
                    ) from exc
                return pub32
        if self._jwks_resolver is not None:
            refreshed = self._jwks_resolver(norm, kid)
            if refreshed is not None:
                self._trusted[norm] = list(refreshed)
                for cand in self._trusted[norm]:
                    if cand.get("kid") == kid:
                        try:
                            _, pub32 = validate_public_jwk(cand)
                        except ValueError as exc:
                            raise AAuthResourceError(
                                "invalid_signature", f"invalid refreshed JWK: {exc}"
                            ) from exc
                        return pub32
        raise AAuthResourceError("unknown_key", f"unknown issuer key {kid!r}")

    def verify_agent_token(
        self, token: str, *, now: int | None = None
    ) -> tuple[dict[str, Any], str]:
        cur = self._now() if now is None else now
        try:
            header, payload, sig, signing_input = decode_jws_parts(token)
        except Exception as exc:
            raise AAuthResourceError("invalid_signature", f"malformed agent JWT: {exc}") from exc
        alg = header.get("alg")
        if not isinstance(alg, str) or alg in _FORBIDDEN_JWS_ALGS or alg != ALLOWED_ALG:
            raise AAuthResourceError("unsupported_algorithm", f"unsupported alg {alg!r}")
        if header.get("typ") != "aa-agent+jwt":
            raise AAuthResourceError("invalid_signature", f"unexpected typ {header.get('typ')!r}")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AAuthResourceError("unknown_key", "agent JWT missing kid")
        iss = payload.get("iss")
        if not isinstance(iss, str) or not iss.startswith("https://"):
            raise AAuthResourceError("issuer_mismatch", "agent JWT iss must be https://")
        ap_pub32 = self._resolve_issuer_jwk(iss, kid)
        if not ed25519_verify(ap_pub32, signing_input, sig):
            raise AAuthResourceError("invalid_signature", "agent JWT signature invalid")

        iat = payload.get("iat")
        exp = payload.get("exp")
        if (
            isinstance(iat, bool)
            or not isinstance(iat, int)
            or isinstance(exp, bool)
            or not isinstance(exp, int)
        ):
            raise AAuthResourceError("invalid_signature", "agent JWT missing integer iat/exp")
        if exp <= iat or (exp - iat) > MAX_TOKEN_TTL_SECONDS:
            raise AAuthResourceError("invalid_signature", "agent JWT lifetime exceeds 24h")
        if cur >= exp:
            raise AAuthResourceError("expired_jwt", "agent JWT expired")
        if iat > cur + self._window:
            raise AAuthResourceError("clock_skew", "agent JWT iat is in the future")

        sub = payload.get("sub")
        if not is_valid_agent_id(sub):
            raise AAuthResourceError("invalid_signature", f"invalid sub {sub!r}")
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti:
            raise AAuthResourceError("invalid_signature", "agent JWT missing jti")
        parent_agent = payload.get("parent_agent")
        if parent_agent is not None and (
            not isinstance(parent_agent, str) or not _check_sub_agent_derivation(sub, parent_agent)
        ):
            raise AAuthResourceError("invalid_signature", "invalid sub-agent derivation")

        cnf = payload.get("cnf")
        if not isinstance(cnf, dict) or not isinstance(cnf.get("jwk"), dict):
            raise AAuthResourceError("invalid_signature", "agent JWT missing cnf.jwk")
        try:
            cnf_jwk, _ = validate_public_jwk(cnf["jwk"])
        except ValueError as exc:
            raise AAuthResourceError("invalid_signature", f"invalid cnf.jwk: {exc}") from exc
        cnf_kid = cnf_jwk.get("kid") or jwk_thumbprint(cnf_jwk)
        return payload, str(cnf_kid)

    def verify_request(
        self,
        *,
        method: str,
        target: str,
        headers: Mapping[str, str],
        body: bytes = b"",
        now: int | None = None,
    ) -> VerifiedAgentIdentity:
        cur = self._now() if now is None else now
        lower = {k.lower(): v for k, v in headers.items()}
        sig_key_hdr = lower.get("signature-key", "")
        if not sig_key_hdr:
            raise AAuthResourceError("invalid_signature", "missing Signature-Key header")

        _, sk_params = parse_signature_key_header(sig_key_hdr, label="sig")
        claims, cnf_kid = self.verify_agent_token(sk_params["jwt"], now=cur)

        sig_input_hdr = lower.get("signature-input", "")
        sig_hdr = lower.get("signature", "")
        if not sig_input_hdr or not sig_hdr:
            raise AAuthResourceError("invalid_signature", "missing Signature-Input or Signature")

        _, pub32 = validate_public_jwk(claims["cnf"]["jwk"])
        components, params, sig_params_raw = parse_signature_input(sig_input_hdr, label="sig")
        sig_bytes = parse_signature_header(sig_hdr, label="sig")
        if len(sig_bytes) != 64:
            raise AAuthResourceError("invalid_signature", "Ed25519 signature must be 64 bytes")

        alg_param = params.get("alg")
        if alg_param is not None:
            if not isinstance(alg_param, str) or alg_param != ALLOWED_SIG_ALG:
                raise AAuthResourceError("unsupported_algorithm", f"unsupported alg {alg_param!r}")
        elif self._require_alg:
            raise AAuthResourceError("invalid_input", "missing required alg parameter")

        created = params.get("created")
        if isinstance(created, bool) or not isinstance(created, int):
            raise AAuthResourceError("invalid_input", "missing integer created parameter")
        if created - cur > self._window:
            raise AAuthResourceError("clock_skew", "Signature-Input created ahead of clock")
        if cur - created > self._window:
            raise AAuthResourceError("invalid_signature", "Signature-Input created expired")

        nonce = params.get("nonce")
        if nonce is not None and (not isinstance(nonce, str) or not nonce):
            raise AAuthResourceError("invalid_input", "nonce must be a non-empty string")
        if nonce is None and self._require_nonce:
            raise AAuthResourceError("invalid_input", "missing required nonce parameter")

        parsed = urllib.parse.urlsplit(target)
        path = parsed.path or "/"
        query = parsed.query
        authority = derive_authority(lower.get("host", "") or parsed.netloc)

        req_comps = ["@method", "@authority", "@path", "signature-key"]
        if query:
            req_comps.append("@query")
        if body:
            req_comps.append("content-digest")
            if "content-type" in lower:
                req_comps.append("content-type")
        missing = [c for c in req_comps if c not in components]
        if missing:
            raise AAuthResourceError(
                "invalid_input",
                f"missing required covered components: {', '.join(missing)}",
                required_input=req_comps,
            )

        if (
            not self._allowed_authorities
            or not authority
            or authority not in self._allowed_authorities
        ):
            raise AAuthResourceError(
                "invalid_signature",
                f"authority {authority!r} does not match configured resource authorities",
            )

        if body and not verify_content_digest(lower.get("content-digest", ""), body):
            raise AAuthResourceError("invalid_signature", "Content-Digest mismatch")

        sig_base = build_signature_base(
            method=method,
            authority=authority,
            path=path,
            query=query,
            headers=headers,
            components=components,
            sig_params_raw=sig_params_raw,
        )
        if not ed25519_verify(pub32, sig_base, sig_bytes):
            raise AAuthResourceError("invalid_signature", "HTTP signature verification failed")

        if nonce is not None:
            self._prune_and_record_nonce(claims["sub"], nonce, cur)

        return VerifiedAgentIdentity(
            sub=claims["sub"],
            iss=claims["iss"].rstrip("/"),
            parent_agent=claims.get("parent_agent"),
            jti=claims["jti"],
            cnf_kid=cnf_kid,
            exp=int(claims["exp"]),
            nonce=nonce,
        )


# ── Process singleton & FastAPI helpers ───────────────────────────────────────

_VERIFIER: AAuthResourceVerifier | None = None


def get_verifier() -> AAuthResourceVerifier:
    global _VERIFIER
    if _VERIFIER is None:
        _VERIFIER = AAuthResourceVerifier.from_env()
    return _VERIFIER


def set_verifier(verifier: AAuthResourceVerifier | None) -> None:
    global _VERIFIER
    _VERIFIER = verifier


def has_aauth_headers(request: Request) -> bool:
    hdrs = request.headers
    return any(k in hdrs for k in ("signature-key", "signature-input", "signature"))


def rag_aauth_enforced() -> bool:
    return _parse_bool_env("RE_AAUTH_ENFORCE_RAG", False)


def allow_legacy_bearer_evidence() -> bool:
    """D5 Phase C compatibility switch for IFRS_EVIDENCE_TOKEN Bearer auth.

    - When AAuth is configured (`get_verifier().is_configured`), defaults to
      `false` (D5: Bearer off by default; requires explicit
      `AAUTH_ALLOW_LEGACY_BEARER_EVIDENCE=true` opt-in until CI#1212 removes it).
    - When AAuth is not configured, defaults to `true` so existing local
      Bearer-only setups continue to work during Phase C migration.
    """
    raw = os.environ.get("AAUTH_ALLOW_LEGACY_BEARER_EVIDENCE", "").strip()
    if raw:
        return _parse_bool_env("AAUTH_ALLOW_LEGACY_BEARER_EVIDENCE", False)
    return not get_verifier().is_configured


async def verify_fastapi_request(request: Request) -> VerifiedAgentIdentity:
    verifier = get_verifier()
    body = await request.body()
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    headers = dict(request.headers.items())
    try:
        identity = verifier.verify_request(
            method=request.method,
            target=target,
            headers=headers,
            body=body,
        )
    except AAuthResourceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "message": exc.message},
            headers=exc.challenge_headers() if exc.status_code == 401 else None,
        ) from exc
    request.state.aauth_agent = identity
    return identity


async def require_rag_aauth(request: Request) -> VerifiedAgentIdentity | None:
    """FastAPI dependency for `/rag/*` routes.

    - Always verifies fail-closed whenever AAuth signature headers are present.
    - When `RE_AAUTH_ENFORCE_RAG=true`, requires a valid AAuth signature on
      every request (refusing unsigned or Bearer-only requests with `401` and
      canonical `Signature-Error` + `AAuth-Requirement` headers).
    """
    if has_aauth_headers(request) or rag_aauth_enforced():
        return await verify_fastapi_request(request)
    return None
