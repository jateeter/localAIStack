"""Registry-aware RE/PE bridge target resolution.

In native multi-engine mode the universe publishes an instance registry
(``RE_REGISTRY_URL``). startUniverse.sh exports the address it serves; the
compose fallback ``http://host.docker.internal:5999/re-registry.json`` is the
fixed-port registry only, since under ``--free-ports`` the port is OS-assigned
(RealityEngine_CI ``.universe-registry-url`` records it). The static
``PE_URL``/``RE_URL`` compose defaults point at Docker single-engine ports
that do not exist in native mode, silently degrading the bridge
(RealityEngine_CI#44).

Resolution order:

  1. The first registry instance whose RE and PE answer ``/api/health``.
  2. The first ``running`` registry instance (bridge will surface degraded
     probes against a live target rather than a dead default).
  3. The env/settings targets (``RE_URL``/``PE_URL``) — only when the
     instance registry is absent or lists nothing running.

The instance registry wins over a live env target. It used to be the other way
round, and in the Docker lane the env defaults answer: they are Manager's TLS
pair, whose TypeScript PE is not an engine instance. Every single-target write
then landed on a PE no engine comparison reads, while the registered engines
got nothing (RealityEngine_CI#363). An engine the registry lists is the
deployment's statement of what to address; env targets are the fallback for a
deployment that publishes none.

Results are cached for a short TTL so the per-request bridge hot path in
``reality_bridge`` does not re-probe on every call.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.request

from config import get_settings
from core import lane_tls

_CACHE_TTL_S = 30.0
_cache: dict = {"at": 0.0, "targets": None}

_PROBE_TIMEOUT_S = 2.0


# Self-signed dev certs are the norm for the RE tls-proxy; mirror the
# RE_SSL_VERIFY contract used by reality_bridge. That is the plaintext lane's
# contract only: on the lane (RE_TLS_CERT set) the context is core/lane_tls's,
# which verifies against the lane CA and presents this service's certificate.
_SSL_VERIFY = os.getenv("RE_SSL_VERIFY", "true").lower() not in ("false", "0", "no")


def _ssl_context() -> ssl.SSLContext:
    if lane_tls.enabled():
        return lane_tls.client_context()
    if _SSL_VERIFY:
        return ssl.create_default_context()
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _probe_health(base_url: str) -> bool:
    """True when GET {base_url}/api/health answers with HTTP 2xx."""
    try:
        req = urllib.request.Request(f"{base_url}/api/health")
        with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT_S, context=_ssl_context()) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _fetch_registry(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=_PROBE_TIMEOUT_S, context=_ssl_context()) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def _running_instances(registry: dict) -> list[dict]:
    return [
        inst
        for inst in registry.get("instances", [])
        if inst.get("status", "running") == "running" and inst.get("re_url") and inst.get("pe_url")
    ]


def resolve_bridge_targets(force_refresh: bool = False) -> dict:
    """Return the active bridge targets.

    Shape: ``{"re_url", "pe_url", "source", "instance"}`` where ``source``
    is ``"env"`` (configured targets, live or registry-less fallback) or
    ``"registry"`` (re-targeted to a registry instance), and ``instance``
    is the registry instance id when source is ``"registry"``.
    """
    now = time.monotonic()
    if not force_refresh and _cache["targets"] is not None and now - _cache["at"] < _CACHE_TTL_S:
        return _cache["targets"]

    s = get_settings()
    env_targets = {
        "re_url": s.re_url,
        "pe_url": s.pe_url,
        "source": "env",
        "instance": None,
    }
    targets = env_targets

    registry_url = os.getenv("RE_REGISTRY_URL", "")
    registry = _fetch_registry(registry_url) if registry_url else None
    if registry:
        running = _running_instances(registry)
        chosen = next(
            (
                inst
                for inst in running
                if _probe_health(inst["re_url"]) and _probe_health(inst["pe_url"])
            ),
            running[0] if running else None,
        )
        if chosen is not None:
            targets = {
                "re_url": chosen["re_url"],
                "pe_url": chosen["pe_url"],
                "source": "registry",
                "instance": chosen.get("id"),
            }

    _cache["at"] = now
    _cache["targets"] = targets
    return targets


def resolve_all_bridge_targets(force_refresh: bool = False) -> list[dict]:
    """Every running RE/PE instance, not just the one that wins selection.

    resolve_bridge_targets returns a single pair, and the whole bridge wrote
    through it — so on a three-engine deployment the ten localai machines
    reached one engine and the parity stage failed every event on the resulting
    machine-count asymmetry (#50).

    Two properties this does not share with the single-target path:

    * **The registry is read regardless of env-target liveness.** The single
      resolver probes RE_URL/PE_URL first and only consults the registry when
      they are dead; startUniverse pins those to one engine, so the registry —
      the only thing that knows the others exist — was ignored on every healthy
      run. Enumerating always is the whole point here.
    * **No unhealthy fallback.** `running[0]` is reached only when no instance
      passed its probes, so the single path deliberately targets one that just
      failed. Here an unreachable instance is reported, not selected.

    The env target is included only when the registry names no running
    instance, so a registry-less deployment still works — and, as in
    resolve_bridge_targets, a live env target never joins a registered set.
    """
    registry_url = os.getenv("RE_REGISTRY_URL", "")
    registry = _fetch_registry(registry_url) if registry_url else None
    instances = _running_instances(registry) if registry else []

    targets: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for inst in instances:
        key = (inst["re_url"], inst["pe_url"])
        if key in seen:
            continue
        seen.add(key)
        targets.append(
            {
                "re_url": inst["re_url"],
                "pe_url": inst["pe_url"],
                "source": "registry",
                "instance": inst.get("id"),
                # `follower` for a conformance follower, which is written to
                # like any engine and never votes (RealityEngine_CI#963). Rust
                # and Go vote since RealityEngine_CI#839 and carry no role.
                "role": inst.get("role"),
                "healthy": _probe_health(inst["re_url"]) and _probe_health(inst["pe_url"]),
            }
        )

    s = get_settings()
    if not targets:
        env_alive = _probe_health(s.re_url) and _probe_health(s.pe_url)
        targets.append(
            {
                "re_url": s.re_url,
                "pe_url": s.pe_url,
                "source": "env",
                "instance": None,
                "healthy": env_alive,
            }
        )
    return targets
