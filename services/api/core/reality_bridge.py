"""
Perception Engine + Reality Engine bridge for localAIStack.

Startup responsibilities (called once from main.py lifespan):
  verify_machine_offsets()   — assert machine JSON perceptualMapping offsets
                               match the Python constants in this module; logs
                               a loud error on drift (does not block startup)
  register_sensors()         — create the two RAG signal sensors in the PE
  import_machine_if_missing()— import rag_corrective_cycle into the RE
  import_session_machines()  — import session_rag_context,
                               session_agent_context, and ai_load_bridge
                               bistable/projection machines
  bind_graph_topology()      — read /graph/schema, auto-assign perceptual space
                               regions, register node-activity sensors, and
                               import topology-tracking machines for each graph

Per-request responsibilities (called from graph node functions):
  push_retrieval_signal()      — write retrieve() output to PE sensor [7440:7444]
  push_grading_signal()        — write grade_documents() output, trigger RE push,
                                 return "generate"|"rewrite"|"abort" decision
  push_agent_activity_signal() — write tool-call / error / reasoning metrics to
                                 PE sensor [7452:7456], trigger RE push, return the
                                 enriched session context dict
  push_node_signal()           — write a node-activity signal to its sensor region
  get_session_context()        — read current carry state from perceptual space
                                 after the most recent push (includes agent
                                 activity classification and AI load tier)

All network calls use short timeouts and suppress exceptions; the bridge is
always optional — a missing or slow PE/RE never blocks graph execution.

Perceptual space layout (256-element vector):
  [7440:7444]   localai_rag_retrieval       — doc_count_norm, avg_score
  [7444:7448]   localai_rag_grading         — kept_ratio, rewrite_count_norm
  [7448:7452]   rag_corrective_cycle        — [generate, rewrite, abort, _] output
  [7452:7456]   localai_agent_activity      — [tool_calls_norm, tool_errors_norm,
                                           reasoning_depth_norm, _] sensor
  [7456:7460]   agent_activity_classifier   — [productive, normal, struggling, _] output
  [7464:7472]   rag topology nodes          — 4 nodes × 2 bytes (see topology_builder)
  [7472:7476]   rag topology output         — [retrieve, grade_documents, generate, rewrite_query]
  [7492:7496] agent topology nodes        — 2 nodes × 2 bytes
  [7496:7500] agent topology output       — [agent, tools, 0, 0]
  [7500:7504] session_rag_context         — bistable carry: [last_generate, last_rewrite, last_abort, _]
  [7504:7508] session_agent_context       — bistable carry: [agent_ever_engaged, tools_ever_used, _, _]
  [272:280] ai_load_bridge              — 2 × 4-byte AI machine input patterns projected
                                          from session carries (nominal/elevated/critical),
                                          feeding AIModelWellness [272:276] and
                                          AIHardwareResilience [276:280]
  (topology offsets computed dynamically by topology_builder.compute_bindings())

  Chunks A [7440:7452] and B [7492:7508] are carved from space freed by relocating
  four terminal DC flip-flop outputs to [7532:7538]; see topology_builder
  docstring and the DC machine JSONs for details.
"""

import copy
import hashlib
import json
import os
import pathlib

import httpx
import structlog

from core import (
    engine_fanout,
    health_bands,
    health_scope,
    lane_tls,
    participant_clock,
    source_observations,
)
from core.bridge_binding import bind
from core.engine_reads import ENGINE_SNAPSHOT_TIMEOUT
from core.pe_sources import (
    activate_sensor_source,
    clear_activation_memo,
    deactivate_lapsed,
    get_sensor_sources,
    quiesce_valueless_sensors,
)
from core.registry_resolver import resolve_all_bridge_targets, resolve_bridge_targets

log = structlog.get_logger()

# TLS for RE/PE calls: the lane's mTLS when RE_TLS_CERT is set, otherwise the
# plaintext lane's RE_SSL_VERIFY (core/lane_tls.py, localAIStack#172).

# ── localAI sensor definitions ────────────────────────────────────────────────
# RAG/agent PE sensors:
#   - rag retrieval  (doc_count_norm, avg_score)        → [7440:7444]
#   - rag grading    (kept_ratio,    rewrite_count_norm) → [7444:7448]
#   - agent activity (tool_calls,    tool_errors,   reasoning_depth) → [7452:7456]
# Health PE sensors (HEALTH_INTEGRATION_ROADMAP T8, core/health_scope.py):
#   - health roll-up (one-hot thriving/balanced/watch/attention) → [7574:7578]
#   - one slot per band in HealthKit scope, allocated dynamically → [7600:7632]
# All sensors bypass auto-assembly and land directly in the named region.

_RAG_SENSORS = [
    {
        "sensorId": "localai_rag_retrieval",
        "name": "localai/rag_retrieval",
        "region": {"offset": 7440, "length": 4},
        "ttlMs": 30_000,
    },
    {
        "sensorId": "localai_rag_grading",
        "name": "localai/rag_grading",
        "region": {"offset": 7444, "length": 4},
        "ttlMs": 30_000,
    },
    {
        "sensorId": "localai_agent_activity",
        "name": "localai/agent_activity",
        "region": {"offset": 7452, "length": 4},
        "ttlMs": 30_000,
    },
]

# Personal health roll-up sensor — [7574:7578], the personal_health_baseline
# input window. Worst band wins over whichever bands are in HealthKit scope
# (core/health_bands.py); the per-band slots are declared by core/health_scope.py
# as scope changes, not here, because their number is not fixed.
_HEALTH_SENSORS = [health_scope.ROLLUP_SENSOR]

# The three per-measure sensors the roll-up replaced. They wrote [7574:7577],
# inside the roll-up's region, so registration removes them from any PE that
# still holds them rather than leaving two writers on one window.
_LEGACY_HEALTH_SENSOR_IDS = (
    "localai_health_hr_ok",
    "localai_health_hrv_ok",
    "localai_health_sleep_ok",
)

# CareKit compliance sensors — [7582:7585].  Pre-normalised ratios [0.0, 1.0].
# Unlike health sensors (binary band normalization), CareKit scalars carry
# ratio values directly: the iOS bridge computes them from OCKStore outcomes.
_CAREKIT_SENSORS = [
    {
        "sensorId": "localai_carekit_med_adherence",
        "name": "localai/carekit/med_adherence",
        "region": {"offset": 7582, "length": 1},
        "ttlMs": 3_600_000,  # 1 h — medication dose window
    },
    {
        "sensorId": "localai_carekit_task_completion",
        "name": "localai/carekit/task_completion",
        "region": {"offset": 7583, "length": 1},
        "ttlMs": 86_400_000,  # 24 h — daily task schedule
    },
    {
        "sensorId": "localai_carekit_symptom_ok",
        "name": "localai/carekit/symptom_ok",
        "region": {"offset": 7584, "length": 1},
        "ttlMs": 86_400_000,  # 24 h — symptom check-in cadence
    },
]

# LOCALAI_MACHINES_DIR, not MACHINES_DIR.
#
# This points at *this stack's own* data/machines — rag_corrective_cycle,
# personal_health_baseline, medication_adherence, the session carries. It is not
# the RealityEngine_Machines corpus and never was.
#
# `MACHINES_DIR` means the corpus repository everywhere else in the workspace,
# and RealityEngine_CI's deploy-validate-agent exports it as such to every child
# process. Under it, every CareKit test here looked for medication_adherence.json
# inside RealityEngine_Machines and failed — twelve red tests that pass
# standalone — until run-all-tests.sh added an `env -u MACHINES_DIR` to paper
# over it. One name, two meanings, in two repos
# (RealityEngine_CI/docs/MACHINES_DIR_SWEEP.md).
#
# The explicit env var also avoids __file__ path arithmetic, which breaks when
# the service/ subtree is mounted at /app: four parents from /app/core/
# overshoots to the filesystem root.
#
# MACHINES_DIR is deliberately NOT honoured as a fallback. Keeping it would keep
# the defect: the only value the surrounding workspace ever injects is the
# corpus repository, which is the wrong directory, and the built-in default
# below is already correct for a bare local run. A fallback here would mean the
# rename changed the name and not the behaviour.
_MACHINES_DIR = pathlib.Path(
    os.getenv(
        "LOCALAI_MACHINES_DIR",
        str(pathlib.Path(__file__).parent.parent.parent.parent / "data" / "machines"),
    )
)
_MACHINE_JSON_PATH = _MACHINES_DIR / "rag_corrective_cycle.json"
_MACHINE_NAME = "localai/rag_corrective_cycle"

_OUTPUT_GENERATE = 7448
_OUTPUT_REWRITE = 7449
_OUTPUT_ABORT = 7450

# agent_activity_classifier output, one-hot at [7456:7460]
_AGENT_ACT_PRODUCTIVE = 7456
_AGENT_ACT_NORMAL = 7457
_AGENT_ACT_STRUGGLING = 7458

# ai_load_bridge writes the same 4-byte tier vector twice starting at 272.
# This is the one localAI write OUTSIDE the reserved band, deliberately: it is a
# bridge into the corpus AI machine input window, not localAI internal state.
# A single 4-byte probe at the first window is enough to decode the tier.
#
# Was six times at 120. The AI machine inputs moved to [256:280] and the first
# four are now written by corpus machines (AGX051-054), so projecting across all
# six would contend with deterministic corpus writers on cells no arbitration
# registry declares — and `localai` has no ranked provider declaration, so such a
# contribution could not resolve. Narrowed to the two inputs no corpus machine
# feeds. See jateeter/localAIStack#48; expected to be revisited when the full
# localAIStack interconnect is wired in, in the manner of the OpenClaw path.
_AI_LOAD_TIER_OFFSET = 272

# personal_health_baseline machine — [7574:7578] input, [7578:7582] output.
# Reserved band [7440:7952] — localaistack-integration, declared in
# RealityEngine_Machines domains/domain-registry.json rangePolicy.reservedRanges.
_HEALTH_MACHINE_PATH = _MACHINES_DIR / "personal_health_baseline.json"
_HEALTH_MACHINE_NAME = "localai/personal_health_baseline"
_HEALTH_OUTPUT_OFFSET = 7578  # one-hot: [thriving, balanced, watch, attention]

# medication_adherence machine — [7582:7586] input, [7586:7590] output.
_CAREKIT_MACHINE_PATH = _MACHINES_DIR / "medication_adherence.json"
_CAREKIT_MACHINE_NAME = "localai/medication_adherence"
_CAREKIT_OUTPUT_OFFSET = 7586  # one-hot: [adherent, partial, lapsed, concern]

# session_health_context bistable carry — reads [7578:7582], writes [7590:7594].
_HEALTH_CARRY_MACHINE_PATH = _MACHINES_DIR / "session_health_context.json"
_HEALTH_CARRY_MACHINE_NAME = "localai/session_health_context"
_HEALTH_CARRY_OFFSET = 7590  # carry: [last_thriving, last_balanced, last_watch, last_attention]

# ── Session context carry machine definitions ─────────────────────────────────

_SESSION_MACHINE_DEFS = [
    {"path": _MACHINES_DIR / "session_rag_context.json", "name": "localai/session_rag_context"},
    {"path": _MACHINES_DIR / "session_agent_context.json", "name": "localai/session_agent_context"},
    {"path": _MACHINES_DIR / "ai_load_bridge.json", "name": "localai/ai_load_bridge"},
    {
        "path": _MACHINES_DIR / "agent_activity_classifier.json",
        "name": "localai/agent_activity_classifier",
    },
    # Phase 4b: health carry — reads personal_health_baseline output [7578:7582], writes carry [7590:7594]
    {"path": _HEALTH_CARRY_MACHINE_PATH, "name": _HEALTH_CARRY_MACHINE_NAME},
]

# Perceptual space indices for session context carry read-back
_SESSION_RAG_OFFSET = 7500  # [last_generate, last_rewrite, last_abort, _]
_SESSION_AGENT_OFFSET = 7504  # [agent_ever_engaged, tools_ever_used, _, _]

_SENSOR_TIMEOUT = httpx.Timeout(1.0)
_PUSH_TIMEOUT = httpx.Timeout(2.0)
# The machine inventory is ~16.4 MB and is read once per import to decide what
# is already there. A push deadline is the wrong budget for it: cpp answers in
# ~1.0s idle, so 2.0s leaves no margin, and the cost of losing that race used to
# be a full re-import.
_INVENTORY_TIMEOUT = httpx.Timeout(30.0)

# ── Offset-drift guard ────────────────────────────────────────────────────────
# Expected perceptualMapping offsets for every machine JSON this bridge owns.
# Keeping a single authoritative table here means offset changes must be mirrored
# in exactly one place; verify_machine_offsets() checks the JSON files agree.
_EXPECTED_MACHINE_OFFSETS = [
    {
        "path": _MACHINE_JSON_PATH,  # rag_corrective_cycle.json
        "input": {"offset": 7440, "length": 8},
        "output": {"offset": 7448, "length": 4},
    },
    {
        "path": _MACHINES_DIR / "session_rag_context.json",
        "input": {"offset": 7448, "length": 4},
        "output": {"offset": 7500, "length": 4},
    },
    {
        "path": _MACHINES_DIR / "session_agent_context.json",
        "input": {"offset": 7492, "length": 16},
        "output": {"offset": 7504, "length": 4},
    },
    {
        "path": _MACHINES_DIR / "ai_load_bridge.json",
        "input": {"offset": 7500, "length": 8},
        "output": {"offset": 272, "length": 8},
    },
    {
        "path": _MACHINES_DIR / "agent_activity_classifier.json",
        "input": {"offset": 7452, "length": 4},
        "output": {"offset": 7456, "length": 4},
    },
    {
        "path": _HEALTH_MACHINE_PATH,  # personal_health_baseline.json
        "input": {"offset": 7574, "length": 4},
        "output": {"offset": 7578, "length": 4},
    },
    # Phase 4a: CareKit medication adherence classifier
    {
        "path": _CAREKIT_MACHINE_PATH,  # medication_adherence.json
        "input": {"offset": 7582, "length": 4},
        "output": {"offset": 7586, "length": 4},
    },
    # Phase 4b: health session carry (reads health output, writes carry)
    {
        "path": _HEALTH_CARRY_MACHINE_PATH,  # session_health_context.json
        "input": {"offset": 7578, "length": 4},
        "output": {"offset": 7590, "length": 4},
    },
]

# Maps sensorId → the machine whose input window that sensor must live inside.
# The drift guard uses this to confirm sensors and their consumer machines stay
# wired together after any offset move.
_SENSOR_TO_MACHINE = {
    "localai_rag_retrieval": "rag_corrective_cycle.json",
    "localai_rag_grading": "rag_corrective_cycle.json",
    "localai_agent_activity": "agent_activity_classifier.json",
    health_scope.ROLLUP_SENSOR_ID: "personal_health_baseline.json",
    "localai_carekit_med_adherence": "medication_adherence.json",
    "localai_carekit_task_completion": "medication_adherence.json",
    "localai_carekit_symptom_ok": "medication_adherence.json",
}

# ── Per-domain baseline machines (generated) ──────────────────────────────────
# One localai/<domain>_baseline machine per accepted domain, generated by
# scripts/generate_domain_machines.py (RealityEngine_Machines#219). The index it
# writes is the single description of them: this module neither lists the
# domains nor hard-codes their cells, so a new domain is a regeneration, not an
# edit here. Same reasoning as _MACHINES_DIR for the env var instead of __file__
# arithmetic.
_DOMAIN_INDEX_PATH = pathlib.Path(
    os.getenv(
        "LOCALAI_DOMAIN_MACHINES_INDEX",
        str(
            pathlib.Path(__file__).parent.parent.parent.parent
            / "config"
            / "domain-machines.index.json"
        ),
    )
)
_DOMAIN_SENSOR_TTL_MS = 86_400_000


def _domain_entries() -> list[dict]:
    """The generated domain machines the index describes; [] when it is unreadable."""
    try:
        return list(json.loads(_DOMAIN_INDEX_PATH.read_text())["generated"])
    except Exception as exc:
        log.warning(
            "reality_bridge.domain_index_unreadable", path=str(_DOMAIN_INDEX_PATH), error=str(exc)
        )
        return []


def _domain_machine_path(entry: dict) -> pathlib.Path:
    return _MACHINES_DIR / "generated" / pathlib.Path(entry["file"]).name


def domain_sensors() -> list[dict]:
    """The roll-up sensor of each domain machine, in the shape _register_sensor_list takes.

    Declared inactive like every integration source; a domain's roll-up becomes
    active with its first value, so declaring eleven more changes nothing any
    engine perceives until localAIStack has something to say about that domain.
    """
    return [
        {
            "sensorId": e["sensorId"],
            "name": f"localai/{e['domain']}/rollup",
            "region": e["input"],
            "ttlMs": _DOMAIN_SENSOR_TTL_MS,
        }
        for e in _domain_entries()
    ]


# ── Topology bindings (populated by bind_graph_topology at startup) ───────────

# {graph_name: {nodes: {node_name: {sensor_id, offset, length}}, ...}}
_TOPOLOGY_BINDINGS: dict = {}


def get_topology_bindings() -> dict:
    """Return the computed topology bindings (for schema introspection)."""
    return _TOPOLOGY_BINDINGS


# ── URL helpers ───────────────────────────────────────────────────────────────
# Registry-aware: dead env defaults are re-targeted to a live registry
# instance (native multi-engine mode) instead of silently degrading.


def _pe_url() -> str:
    return resolve_bridge_targets()["pe_url"]


def _re_url() -> str:
    return resolve_bridge_targets()["re_url"]


# ── Startup: offset-drift guard ──────────────────────────────────────────────


def verify_machine_offsets() -> list[str]:
    """
    Assert that every machine JSON's perceptualMapping matches the offsets this
    module expects, and that the Python offset constants align with the JSON
    output regions they read back. Returns the list of mismatch strings (empty
    when everything agrees). On any mismatch emits a single structured error
    log — startup is NOT blocked so the bridge remains optional, but the error
    is loud enough that CI and operators will notice immediately.

    Rationale: all of the silent-bad-output bugs we've hit in this module were
    caused by a machine JSON's offset drifting away from a Python constant
    (or vice versa). One structural check catches that entire class.
    """
    mismatches: list[str] = []

    for spec in _EXPECTED_MACHINE_OFFSETS:
        path = spec["path"]
        try:
            data = json.loads(path.read_text())
        except Exception as exc:
            mismatches.append(f"{path.name}: read failed: {exc}")
            continue
        pm = data.get("machine", {}).get("perceptualMapping") or {}
        for side in ("input", "output"):
            actual = pm.get(side) or {}
            expected = spec[side]
            if (
                actual.get("offset") != expected["offset"]
                or actual.get("length") != expected["length"]
            ):
                mismatches.append(
                    f"{path.name}.{side}: expected "
                    f"offset={expected['offset']} length={expected['length']}; "
                    f"got offset={actual.get('offset')} length={actual.get('length')}"
                )

    # Each sensor must land inside the input window of the machine that consumes it.
    # Check all sensor lists: RAG, health, and CareKit.
    machines_by_filename = {spec["path"].name: spec for spec in _EXPECTED_MACHINE_OFFSETS}
    all_sensors = _RAG_SENSORS + _HEALTH_SENSORS + _CAREKIT_SENSORS
    for sensor in all_sensors:
        sid = sensor["sensorId"]
        fname = _SENSOR_TO_MACHINE.get(sid)
        if fname is None:
            mismatches.append(f"sensor {sid}: no consumer machine mapped in _SENSOR_TO_MACHINE")
            continue
        spec = machines_by_filename.get(fname)
        if spec is None:
            mismatches.append(
                f"sensor {sid}: _SENSOR_TO_MACHINE points at {fname} "
                f"but no such machine in _EXPECTED_MACHINE_OFFSETS"
            )
            continue
        sr = sensor["region"]
        m_start = spec["input"]["offset"]
        m_end = m_start + spec["input"]["length"]
        if sr["offset"] < m_start or sr["offset"] + sr["length"] > m_end:
            mismatches.append(
                f"sensor {sid}: region {sr} outside {fname} input [{m_start}:{m_end}]"
            )

    # Generated domain machines: the file on disk must agree with the index the
    # sensors are declared from, or a roll-up would land outside its consumer.
    for entry in _domain_entries():
        path = _domain_machine_path(entry)
        try:
            pm = json.loads(path.read_text()).get("machine", {}).get("perceptualMapping") or {}
        except Exception as exc:
            mismatches.append(f"{path.name}: read failed: {exc}")
            continue
        for side in ("input", "output"):
            actual, expected = pm.get(side) or {}, entry[side]
            if (actual.get("offset"), actual.get("length")) != (
                expected["offset"],
                expected["length"],
            ):
                mismatches.append(
                    f"{path.name}.{side}: index says {expected}; "
                    f"file has offset={actual.get('offset')} length={actual.get('length')}"
                )

    # Python readback constants must match the rag_corrective_cycle output region
    if (_OUTPUT_GENERATE, _OUTPUT_REWRITE, _OUTPUT_ABORT) != (7448, 7449, 7450):
        mismatches.append(
            f"_OUTPUT_(GENERATE,REWRITE,ABORT)="
            f"({_OUTPUT_GENERATE},{_OUTPUT_REWRITE},{_OUTPUT_ABORT}) "
            f"does not match rag_corrective_cycle output [7448:7452]"
        )
    if _SESSION_RAG_OFFSET != 7500:
        mismatches.append(
            f"_SESSION_RAG_OFFSET={_SESSION_RAG_OFFSET} != 7500 (session_rag_context output offset)"
        )
    if _SESSION_AGENT_OFFSET != 7504:
        mismatches.append(
            f"_SESSION_AGENT_OFFSET={_SESSION_AGENT_OFFSET} "
            f"!= 7504 (session_agent_context output offset)"
        )

    if mismatches:
        log.error(
            "reality_bridge.offset_drift_detected",
            count=len(mismatches),
            mismatches=mismatches,
            note="machine JSONs are out of sync with Python constants — "
            "RE routing will be silently incorrect",
        )
    else:
        log.info(
            "reality_bridge.offset_verification_ok",
            machines=[spec["path"].name for spec in _EXPECTED_MACHINE_OFFSETS],
        )

    return mismatches


# ── Startup: sensor registration (RAG + health) ──────────────────────────────


def _register_sensor_list(
    client: httpx.Client, sensors: list, existing: dict, pe_url: str | None = None
) -> None:
    """Register a list of sensor defs; idempotent (skips existing sensorIds).

    Registered inactive. An active source contributes its region to every
    vector the PE assembles whether or not it has ever been fed, so registering
    active meant the mere act of connecting localAIStack changed what each
    engine perceived — on a three-engine deployment, nine sensors went active
    carrying nothing and the engines' input vectors diverged before any localAI
    traffic existed. `_write_sensor` activates a source once it carries a
    value; until then it is declared but silent.
    """
    for sensor in sensors:
        sid = sensor["sensorId"]
        if sid in existing:
            log.info("reality_bridge.sensor_exists", sensor_id=sid)
            continue
        payload = {
            "type": "sensor",
            "name": sensor["name"],
            "region": sensor["region"],
            "active": False,
            "sensorId": sid,
            "lastValue": [],
            "lastUpdated": None,
            "ttlMs": sensor["ttlMs"],
        }
        r = client.post(f"{pe_url or _pe_url()}/api/sources", json=payload)
        r.raise_for_status()
        log.info("reality_bridge.sensor_registered", sensor_id=sid, region=sensor["region"])


def register_sensors() -> bool:
    """Create the RAG, health and CareKit sensor sources in every running PE (#50).

    Sensors were registered into one PE for the same reason machines were
    imported into one RE, and with the same consequence: the engines ran on
    different input. Reported per instance so a partial fan-out is visible.

    Fan-out applies to *declaration* only. Every engine learns the same sensor
    regions exist; none of them starts perceiving one until that engine's own
    data flow begins.
    """
    targets = _re_targets()
    if not targets:
        log.warning("reality_bridge.no_targets", label="sensors")
        return False

    domain_sensor_defs = domain_sensors()
    all_sensor_ids = [
        s["sensorId"]
        for s in _RAG_SENSORS + _HEALTH_SENSORS + _CAREKIT_SENSORS + domain_sensor_defs
    ]
    # A PE that restarted or was pruned holds inactive sources again, so a memo
    # carried over from the previous registration would suppress reactivation.
    clear_activation_memo()
    overall = True
    for target in targets:
        pe_url = target["pe_url"]
        instance = target.get("instance") or "env"
        try:
            with participant_clock.engine_client(
                timeout=_SENSOR_TIMEOUT, verify=lane_tls.httpx_verify()
            ) as client:
                existing = get_sensor_sources(client, pe_url)
                _register_sensor_list(client, _RAG_SENSORS, existing, pe_url)
                _register_sensor_list(client, _HEALTH_SENSORS, existing, pe_url)
                _register_sensor_list(client, _CAREKIT_SENSORS, existing, pe_url)
                _register_sensor_list(client, domain_sensor_defs, existing, pe_url)
                _remove_legacy_health_sensors(client, existing, pe_url)
                quiesced = quiesce_valueless_sensors(client, all_sensor_ids, existing, pe_url)
            log.info(
                "reality_bridge.sensors_registered",
                instance=instance,
                pe_url=pe_url,
                quiesced=quiesced,
            )
        except Exception as exc:
            overall = False
            log.warning(
                "reality_bridge.register_failed",
                error=str(exc),
                instance=instance,
                pe_url=pe_url,
                note="RAG pipeline runs normally without RE telemetry",
            )
    return overall


def _remove_legacy_health_sensors(client: httpx.Client, existing: dict, pe_url: str) -> None:
    """Delete the pre-roll-up health sensors from a PE: absent, not zero."""
    for sid in _LEGACY_HEALTH_SENSOR_IDS:
        source = existing.get(sid)
        if not source or not source.get("id"):
            continue
        r = client.delete(f"{pe_url}/api/sources/{source['id']}")
        r.raise_for_status()
        source_observations.record_removal("source", pe_url, source, "legacy_sensor_retired")
        log.info("reality_bridge.legacy_health_sensor_removed", sensor_id=sid, pe_url=pe_url)


def follow_health_scope() -> list[dict]:
    """Reconcile localAI's health slots against HealthKit scope on every PE.

    Each engine's PE holds its own scope, so each is reconciled on its own;
    one engine being down does not stop the others. Returns the summaries.
    """
    return [health_scope.reconcile(target) for target in _re_targets()]


def import_machine_if_missing() -> bool:
    """Import rag_corrective_cycle into every running RE (#50)."""
    try:
        machine_json = json.loads(_MACHINE_JSON_PATH.read_text())
    except Exception as exc:
        log.warning(
            "reality_bridge.machine_json_not_found", path=str(_MACHINE_JSON_PATH), error=str(exc)
        )
        return False
    return import_machines_everywhere([(_MACHINE_NAME, machine_json)], "rag_corrective_cycle")


def import_session_machines() -> bool:
    """Import the localAI session-side machines into every running RE (#50).

    - session_rag_context   (bistable carry: last RAG routing decision)
    - session_agent_context (bistable carry: agent engagement flags)
    - ai_load_bridge        (projects session carries to the AI machine inputs
                             at [272:280] that no corpus machine feeds)
    - agent_activity_classifier
    """
    machines: list[tuple[str, dict]] = []
    for defn in _SESSION_MACHINE_DEFS:
        try:
            machines.append((defn["name"], json.loads(defn["path"].read_text())))
        except Exception as exc:
            log.warning(
                "reality_bridge.session_machine_json_not_found",
                path=str(defn["path"]),
                error=str(exc),
            )
    if not machines:
        return False
    return import_machines_everywhere(machines, "session")


def import_domain_machines() -> bool:
    """Import the generated per-domain baseline machines into every running RE.

    False when the index describes none: a deployment without them has fewer
    localAI machines than the contract (docs/MACHINE_CONTRACT.md) says it runs.
    """
    machines: list[tuple[str, dict]] = []
    for entry in _domain_entries():
        path = _domain_machine_path(entry)
        try:
            machines.append((entry["name"], json.loads(path.read_text())))
        except Exception as exc:
            log.warning(
                "reality_bridge.domain_machine_json_not_found", path=str(path), error=str(exc)
            )
    if not machines:
        return False
    return import_machines_everywhere(machines, "domain")


def import_carekit_machine() -> bool:
    """Import medication_adherence into every running RE (#50)."""
    try:
        machine_json = json.loads(_CAREKIT_MACHINE_PATH.read_text())
    except Exception as exc:
        log.warning(
            "reality_bridge.carekit_machine_json_not_found",
            path=str(_CAREKIT_MACHINE_PATH),
            error=str(exc),
        )
        return False
    return import_machines_everywhere([(_CAREKIT_MACHINE_NAME, machine_json)], "carekit")


def import_health_machines() -> bool:
    """Import personal_health_baseline into every running RE (#50)."""
    try:
        machine_json = json.loads(_HEALTH_MACHINE_PATH.read_text())
    except Exception as exc:
        log.warning(
            "reality_bridge.health_machine_json_not_found",
            path=str(_HEALTH_MACHINE_PATH),
            error=str(exc),
        )
        return False
    return import_machines_everywhere([(_HEALTH_MACHINE_NAME, machine_json)], "health")


def get_session_context(ps: list) -> dict:
    """
    Extract session carry state from a perceptual space vector returned by
    a /api/push response.  Safe to call with a short or empty ps list.

    Returns a dict with:
      rag            — "generate" | "rewrite" | "abort" | None
      agent          — {"ever_engaged": bool, "tools_ever_used": bool}
      agent_activity — "productive" | "normal" | "struggling" | None
                       (output of agent_activity_classifier at [7456:7460])
      ai_load_tier   — "nominal" | "elevated" | "critical" | None
                       (decoded from the ai_load_bridge projection at [272:276])
      health_state   — "thriving" | "balanced" | "watch" | "attention" | None
                       (from session_health_context carry at [7590:7594]; None
                        until the first health push this RE session)
    """

    def _safe(idx: int) -> float:
        return ps[idx] if len(ps) > idx else 0.0

    gen = _safe(_SESSION_RAG_OFFSET)
    rew = _safe(_SESSION_RAG_OFFSET + 1)
    abt = _safe(_SESSION_RAG_OFFSET + 2)

    if gen >= 0.5:
        last_rag = "generate"
    elif rew >= 0.5:
        last_rag = "rewrite"
    elif abt >= 0.5:
        last_rag = "abort"
    else:
        last_rag = None

    return {
        "rag": last_rag,
        "agent": {
            "ever_engaged": _safe(_SESSION_AGENT_OFFSET) >= 0.5,
            "tools_ever_used": _safe(_SESSION_AGENT_OFFSET + 1) >= 0.5,
        },
        "agent_activity": _decode_agent_activity(ps),
        "ai_load_tier": get_ai_load_tier(ps),
        "health_state": get_health_state_from_carry(ps),
    }


def _decode_agent_activity(ps: list) -> str | None:
    """One-hot decode of agent_activity_classifier output at [7456:7460]."""

    def _safe(idx: int) -> float:
        return ps[idx] if len(ps) > idx else 0.0

    prod = _safe(_AGENT_ACT_PRODUCTIVE)
    normal = _safe(_AGENT_ACT_NORMAL)
    strug = _safe(_AGENT_ACT_STRUGGLING)
    if prod >= 0.5:
        return "productive"
    if strug >= 0.5:
        return "struggling"
    if normal >= 0.5:
        return "normal"
    return None


def get_ai_load_tier(ps: list) -> str | None:
    """
    Decode which tier ai_load_bridge projected this push by inspecting the
    first 4-byte window it writes (both windows are identical). Patterns:
      nominal  → [0.15, 0.30, 0.20, 0.10]
      elevated → [0.62, 0.65, 0.58, 0.60]
      critical → [0.92, 0.95, 0.88, 0.91]
    Uses the first element as a cheap discriminator with tolerant thresholds,
    since PE quantization and arbiter composition can shift the exact value
    slightly on replay. Returns None when ai_load_bridge has not yet written
    (e.g. before the first /api/push or when all session carries are cold).
    """
    if len(ps) <= _AI_LOAD_TIER_OFFSET:
        return None
    v0 = ps[_AI_LOAD_TIER_OFFSET]
    if v0 >= 0.80:
        return "critical"
    if v0 >= 0.45:
        return "elevated"
    if v0 >= 0.10:
        return "nominal"
    return None


def get_health_state(ps: list) -> str | None:
    """
    Decode the personal_health_baseline output from perceptualSpace[7578:7582].
    The four states are one-hot and mutually exclusive; the first ≥ 0.5 wins.

    Returns "thriving" | "balanced" | "watch" | "attention" | None.
    None means the machine has not yet written (no health sensors pushed).
    """

    def _safe(idx: int) -> float:
        return ps[idx] if len(ps) > idx else 0.0

    if _safe(_HEALTH_OUTPUT_OFFSET) >= 0.5:
        return "thriving"
    if _safe(_HEALTH_OUTPUT_OFFSET + 1) >= 0.5:
        return "balanced"
    if _safe(_HEALTH_OUTPUT_OFFSET + 2) >= 0.5:
        return "watch"
    if _safe(_HEALTH_OUTPUT_OFFSET + 3) >= 0.5:
        return "attention"
    return None


def get_health_state_from_carry(ps: list) -> str | None:
    """
    Decode health state from the session carry at [7590:7594].

    Differs from get_health_state() which reads the live classifier output at
    [7578:7582]. The carry persists between health pushes via PE carry-forward
    semantics, so this returns the last-seen health state even when no health
    sensor has been pushed in the current RE session cycle.

    Returns "thriving" | "balanced" | "watch" | "attention" | None.
    None when the carry region is all-zero (no health push has occurred yet).
    """

    def _safe(idx: int) -> float:
        return ps[idx] if len(ps) > idx else 0.0

    if _safe(_HEALTH_CARRY_OFFSET) >= 0.5:
        return "thriving"
    if _safe(_HEALTH_CARRY_OFFSET + 1) >= 0.5:
        return "balanced"
    if _safe(_HEALTH_CARRY_OFFSET + 2) >= 0.5:
        return "watch"
    if _safe(_HEALTH_CARRY_OFFSET + 3) >= 0.5:
        return "attention"
    return None


# T4: the RE read chat falls back to is cached this long per engine.
_HEALTH_STATE_CACHE_S = 30.0
_health_state_cache: dict[str, tuple[float, str | None]] = {}


def current_health_state() -> str | None:
    """Health state for chat, without a network round trip when localAI knows it.

    First the scope follower's last state for the bound engine. The follower
    computes the roll-up itself every HEALTH_SCOPE_INTERVAL_S, so this is as
    fresh as the RE's own output and costs nothing to read. When the follower
    has no state (no HealthKit data, a roll-up written by the health push
    script or push_health_signal(), or the follower is
    off), fall back to reading the RE, cached for _HEALTH_STATE_CACHE_S so a
    conversation does not pay a round trip on every turn.
    """
    # Every addressed engine's state, held to parity (core.engine_fanout).
    return engine_fanout.agree("health_state", engine_fanout.fan_out(health_state_for), None)


def health_state_for(target: dict) -> str | None:
    """current_health_state() for one engine."""
    import time

    summary = health_scope.last_summary(target["pe_url"])
    if summary and summary.get("state"):
        return summary["state"]
    key = target["re_url"]
    now = time.monotonic()
    hit = _health_state_cache.get(key)
    if hit and now - hit[0] < _HEALTH_STATE_CACHE_S:
        return hit[1]
    state = get_current_health_state(key)
    _health_state_cache[key] = (now, state)
    return state


def get_current_health_state(re_url: str | None = None) -> str | None:
    """
    Read the current health state from the RE perceptual space without
    triggering a new PE push. Uses GET /api/perceptual-simulation/state on the
    RE, reads the live classifier output at [7578:7582] first, then falls back
    to the session carry at [7590:7594] (populated by session_health_context
    bistable machine from prior pushes this RE session).

    Returns "thriving" | "balanced" | "watch" | "attention" | None.
    None when the RE is unreachable or no health push has occurred in this RE session.
    """
    try:
        with participant_clock.engine_client(
            timeout=_SENSOR_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as client:
            r = client.get(
                f"{re_url or _re_url()}/api/perceptual-simulation/state",
                timeout=ENGINE_SNAPSHOT_TIMEOUT,
            )
            r.raise_for_status()
            ps = r.json().get("state", {}).get("perceptualSpace", [])
            # Prefer live output; fall back to carry when classifier is silent.
            state = get_health_state(ps) or get_health_state_from_carry(ps)
            log.debug("reality_bridge.health_state_current", state=state)
            return state
    except Exception as exc:
        log.debug("reality_bridge.health_state_read_failed", error=str(exc))
        return None


def get_carekit_state(ps: list) -> str | None:
    """
    Decode the medication_adherence output from perceptualSpace[7586:7590].
    The four states are one-hot and mutually exclusive; the first ≥ 0.5 wins.

    Returns "adherent" | "partial" | "lapsed" | "concern" | None.
    None means the machine has not yet written (no CareKit sensors pushed).
    """

    def _safe(idx: int) -> float:
        return ps[idx] if len(ps) > idx else 0.0

    if _safe(_CAREKIT_OUTPUT_OFFSET) >= 0.5:
        return "adherent"
    if _safe(_CAREKIT_OUTPUT_OFFSET + 1) >= 0.5:
        return "partial"
    if _safe(_CAREKIT_OUTPUT_OFFSET + 2) >= 0.5:
        return "lapsed"
    if _safe(_CAREKIT_OUTPUT_OFFSET + 3) >= 0.5:
        return "concern"
    return None


# ── Per-request: personal health signal write ─────────────────────────────────


def push_health_signal(
    hr_bpm: float,
    hrv_sdnn_ms: float,
    sleep_hours: float,
) -> str:
    """
    Grade raw health readings through the band table, write the worst-band-wins
    roll-up to the PE, push so personal_health_baseline evaluates it, and
    return the decoded health state.

    A library entry point with no non-test caller; the health push script
    (scripts/simulate_health_push.py) writes the roll-up itself. On a device, the bridge's families
    reach the PE directly and ``follow_health_scope`` grades them; this grades
    readings a caller already holds, against the same thresholds
    (data/health/health_bands.json): heart rate on the pulse band, HRV on the
    hrv band, sleep on the sleep band.

    Returns: "thriving" | "balanced" | "watch" | "attention"
    Falls back to "watch" when the PE/RE is unreachable (safe default —
    watch prompts the AI to be mindful without assuming a crisis).
    """
    grades = health_grades(hr_bpm, hrv_sdnn_ms, sleep_hours)
    state = health_bands.rollup(list(grades.values()))

    # Graded once, written identically to every addressed engine
    # (core.engine_fanout); each engine's decoded state is held to parity.
    def one(target: dict) -> str:
        try:
            with participant_clock.engine_client(
                timeout=_SENSOR_TIMEOUT, verify=lane_tls.httpx_verify()
            ) as client:
                health_scope.write_rollup(client, target["pe_url"], state)
        except Exception as exc:
            log.debug(
                "reality_bridge.write_skipped",
                sensor_id=health_scope.ROLLUP_SENSOR_ID,
                error=str(exc),
            )
        return _trigger_push_and_read_health(target)

    results = engine_fanout.fan_out(one)
    if not results:
        log.warning("reality_bridge.write_unbound", sensor_id=health_scope.ROLLUP_SENSOR_ID)
    return engine_fanout.agree("health_signal", results, "watch")


def health_grades(hr_bpm: float, hrv_sdnn_ms: float, sleep_hours: float) -> dict[str, str]:
    """Per-band grades for raw readings: {"pulse", "hrv", "sleep"} → ok|watch|concern."""
    table = health_bands.load_bands()
    return {
        "pulse": health_bands.grade_raw(health_bands.band(table, "pulse"), hr_bpm),
        "hrv": health_bands.grade_raw(health_bands.band(table, "hrv"), hrv_sdnn_ms),
        "sleep": health_bands.grade_raw(health_bands.band(table, "sleep"), sleep_hours),
    }


def _trigger_push_and_read_health(target: dict | None = None) -> str:
    """POST /api/push, read personal_health_baseline output at [7578:7582]."""
    target = target or bind()
    if target is None:
        return "watch"
    try:
        with participant_clock.engine_client(
            timeout=_PUSH_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as client:
            deactivate_lapsed(client, target["pe_url"])
            r = client.post(f"{target['pe_url']}/api/push")
            r.raise_for_status()
            data = r.json()
            ps = data.get("step", {}).get("perceptualSpace", [])
            state = get_health_state(ps)
            log.info(
                "reality_bridge.health_state_read",
                state=state,
                global_step=data.get("globalStep"),
                instance=target.get("instance"),
            )
            return state or "watch"
    except Exception as exc:
        log.debug("reality_bridge.health_push_skipped", error=str(exc))
    return "watch"


# ── Per-request: CareKit compliance signal write ─────────────────────────────


def push_carekit_signal(
    med_adherence_ratio: float,  # doses taken / doses scheduled — [0.0, 1.0]
    task_completion_ratio: float,  # CareKit tasks completed / scheduled — [0.0, 1.0]
    symptom_ok: float,  # 1.0 = no/low symptoms; 0.0 = moderate+ symptoms
) -> str:
    """
    Write CareKit compliance scalars to PE, trigger a push so the
    medication_adherence machine evaluates them, and return the decoded state.

    Unlike push_health_signal() which performs band normalization (bpm → 0/1),
    these values are already [0.0, 1.0] ratios — the iOS CareKit bridge or the
    simulate script computes them from OCKStore outcomes before calling here.

    Returns: "adherent" | "partial" | "lapsed" | "concern"
    Falls back to "partial" when the PE/RE is unreachable (safe default —
    partial prompts gentle re-engagement without assuming a crisis).
    """
    # Clamp to [0, 1] to guard against caller arithmetic errors
    med = max(0.0, min(1.0, med_adherence_ratio))
    task = max(0.0, min(1.0, task_completion_ratio))
    symp = max(0.0, min(1.0, symptom_ok))

    def one(target: dict) -> str:
        _write_sensor("localai_carekit_med_adherence", [med], target)
        _write_sensor("localai_carekit_task_completion", [task], target)
        _write_sensor("localai_carekit_symptom_ok", [symp], target)
        return _trigger_push_and_read_carekit(target)

    return engine_fanout.agree("carekit_signal", engine_fanout.fan_out(one), "partial")


def _trigger_push_and_read_carekit(target: dict | None = None) -> str:
    """POST /api/push, read medication_adherence output at [7586:7590]."""
    target = target or bind()
    if target is None:
        return "partial"
    try:
        with participant_clock.engine_client(
            timeout=_PUSH_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as client:
            deactivate_lapsed(client, target["pe_url"])
            r = client.post(f"{target['pe_url']}/api/push")
            r.raise_for_status()
            data = r.json()
            ps = data.get("step", {}).get("perceptualSpace", [])
            state = get_carekit_state(ps)
            log.info(
                "reality_bridge.carekit_state_read",
                state=state,
                global_step=data.get("globalStep"),
                instance=target.get("instance"),
            )
            return state or "partial"
    except Exception as exc:
        log.debug("reality_bridge.carekit_push_skipped", error=str(exc))
    return "partial"


# ── Startup: graph topology binding ──────────────────────────────────────────


def bind_graph_topology() -> bool:
    """
    Read the node lists from the compiled LangGraph graphs, compute
    perceptual space region assignments, register PE sensors for each node,
    and import topology-tracking CES machines into the RE.

    Populates _TOPOLOGY_BINDINGS so push_node_signal() works at request time.
    """
    global _TOPOLOGY_BINDINGS

    try:
        from core.topology_builder import build_machine_json, compute_bindings

        bindings = compute_bindings()
    except Exception as exc:
        log.warning("reality_bridge.topology_bindings_failed", error=str(exc))
        return False

    _TOPOLOGY_BINDINGS = bindings
    ok = True

    # Register PE sensors for every node in every graph
    try:
        with participant_clock.engine_client(
            timeout=_SENSOR_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as pe_client:
            node_infos = [
                node_info
                for graph_binding in bindings.values()
                for node_info in graph_binding["nodes"].values()
            ]
            # Existence was checked against the default PE while the POSTs went
            # to every target, so an engine missing a sensor the default already
            # had never got it. Check each engine against its own sources.
            for target in _re_targets():
                pe_url = target["pe_url"]
                existing = get_sensor_sources(pe_client, pe_url)
                for node_info in node_infos:
                    sid = node_info["sensor_id"]
                    if sid in existing:
                        log.info("reality_bridge.topo_sensor_exists", sensor_id=sid, pe_url=pe_url)
                        continue
                    payload = {
                        "type": "sensor",
                        "name": node_info["pe_name"],
                        "region": {
                            "offset": node_info["offset"],
                            "length": node_info["length"],
                        },
                        # Inactive until a node actually signals; see
                        # _register_sensor_list.
                        "active": False,
                        "sensorId": sid,
                        "lastValue": [],
                        "lastUpdated": None,
                        "ttlMs": 10_000,  # short TTL — nodes complete in seconds
                    }
                    r = pe_client.post(f"{pe_url}/api/sources", json=payload)
                    r.raise_for_status()
                    log.info(
                        "reality_bridge.topo_sensor_registered",
                        sensor_id=sid,
                        offset=node_info["offset"],
                        pe_url=pe_url,
                    )
                quiesced = quiesce_valueless_sensors(
                    pe_client, [n["sensor_id"] for n in node_infos], existing, pe_url
                )
                if quiesced:
                    log.info("reality_bridge.topo_sensors_quiesced", count=quiesced, pe_url=pe_url)
    except Exception as exc:
        log.warning("reality_bridge.topo_sensor_registration_failed", error=str(exc))
        ok = False

    # Import topology machines into every running RE (#50). These are built
    # from the live graphs rather than read from a file, so they go through the
    # same fan-out primitive as the file-backed ones.
    try:
        from core.topology_builder import build_machine_json

        topo: list[tuple[str, dict]] = []
        for graph_name, graph_binding in bindings.items():
            topo.append(
                (f"localai/{graph_name}_topology", build_machine_json(graph_name, graph_binding))
            )
        if topo and not import_machines_everywhere(topo, "topology"):
            ok = False
    except Exception as exc:
        log.warning("reality_bridge.topo_machine_import_failed", error=str(exc))
        ok = False

    return ok


# ── Per-request: RAG signal writes ───────────────────────────────────────────


def push_retrieval_signal(doc_count: int, avg_score: float) -> None:
    """
    Write retrieval outcome to PE sensor region [7440:7444] after retrieve() runs.
      [0] doc_count normalized   min(count / 10, 1.0)
      [1] avg_relevance_score    clamped to [0, 1]
      [2–3] reserved 0.0
    """
    values = [
        min(doc_count / 10.0, 1.0),
        float(max(0.0, min(1.0, avg_score))),
        0.0,
        0.0,
    ]
    engine_fanout.fan_out(lambda target: _write_sensor("localai_rag_retrieval", values, target))


def push_grading_signal(
    retrieved_count: int,
    kept_count: int,
    rewrite_count: int,
) -> str:
    """
    Write grading outcome to PE sensor region [7444:7448], trigger a PE push so
    the rag_corrective_cycle machine processes the assembled vector, then read
    the machine's routing decision from perceptualSpace[7448:7452].

      [0] kept / retrieved ratio   [0, 1]
      [1] rewrite_count / 2        [0, 1]  (2 rewrites = max)
      [2–3] reserved 0.0

    Returns: "generate" | "rewrite" | "abort"
    Falls back to "rewrite" when the PE/RE is unreachable.
    """
    values = [
        kept_count / max(retrieved_count, 1),
        min(rewrite_count / 2.0, 1.0),
        0.0,
        0.0,
    ]

    def one(target: dict) -> str:
        _write_sensor("localai_rag_grading", values, target)
        return _trigger_push_and_read_routing(target)

    return engine_fanout.agree("rag_routing", engine_fanout.fan_out(one), "rewrite")


def push_agent_activity_signal(
    tool_calls: int,
    tool_errors: int,
    reasoning_steps: int,
) -> dict:
    """
    Agent-side analog of push_grading_signal. Writes an activity vector to the
    localai_agent_activity sensor at [7452:7456], triggers a PE push so the
    agent_activity_classifier can fire on the same cycle, then reads back the
    full session context from perceptualSpace.

      [0] tool_calls_norm       min(tool_calls / 5, 1.0)
      [1] tool_errors_norm      min(tool_errors / 3, 1.0)
      [2] reasoning_depth_norm  min(reasoning_steps / 10, 1.0)
      [3] reserved 0.0

    Returns the session-context dict as produced by get_session_context() —
    including the freshly-written agent_activity classification. Returns a
    dict of all-None values when the PE/RE is unreachable (graceful degrade).
    """
    values = [
        min(tool_calls / 5.0, 1.0),
        min(tool_errors / 3.0, 1.0),
        min(reasoning_steps / 10.0, 1.0),
        0.0,
    ]

    def one(target: dict) -> dict:
        _write_sensor("localai_agent_activity", values, target)
        return _trigger_push_and_read_session(target)

    return engine_fanout.agree(
        "agent_activity", engine_fanout.fan_out(one), _trigger_push_and_read_session_default()
    )


# ── Per-request: node activity signals ───────────────────────────────────────


def push_node_signal(
    graph_name: str,
    node_name: str,
    value: float = 1.0,
    trigger_push: bool = True,
) -> None:
    """
    Write a node-activity signal to the PE sensor assigned to this node.

    Call with value=1.0 at the start of a node and value=0.0 at the end.
    When trigger_push=True (default for node-start), also triggers a PE push
    so the topology machine in the RE sees the update in near-real-time.

    Silently no-ops if _TOPOLOGY_BINDINGS is not yet populated (bridge not ready).
    """
    node_info = _TOPOLOGY_BINDINGS.get(graph_name, {}).get("nodes", {}).get(node_name)
    if not node_info:
        return

    def one(target: dict) -> None:
        _write_sensor(node_info["sensor_id"], [value, 0.0], target)
        if trigger_push:
            _trigger_push_fire_and_forget(target)

    engine_fanout.fan_out(one)


# ── Internal helpers ──────────────────────────────────────────────────────────


def _get_existing_machine_names(client: httpx.Client, re_url: str | None = None) -> set | None:
    """Names the engine already holds, or **None** when that could not be read.

    `None` and `set()` are different answers and must not be conflated. An
    empty set means "this engine holds nothing", which makes every machine new
    and triggers a full import. A failed read means "I do not know", and
    importing on that basis is the most destructive available interpretation of
    not knowing.

    This returned `set()` on any exception, so a read that timed out re-imported
    the entire localai set. On 2026-09-11 that produced six machines resident
    twice on one engine of three — 1344 against 1338 — and every fold they
    produced was emitted twice (RealityEngine_Scala#114, which this explains and
    which is *not* an engine defect).

    The read is not comfortable: `GET /api/machines` is ~16.4 MB and cpp answers
    in ~1.0s against a 2.0s client timeout, so losing the race is ordinary
    rather than exotic. `_INVENTORY_TIMEOUT` gives it its own budget, because a
    corpus listing is not a push and should not inherit a push's deadline.

    Same rule the parity harness already applies to source sets
    (`RealityEngine_CI/scripts/CLAUDE.md`): a set that could not be read is
    recorded as an error, never as an empty set.
    """
    inventory = _get_existing_machines(client, re_url)
    return None if inventory is None else set(inventory)


# Metadata key carrying the hash of the definition a machine was imported from.
# Engines return machine metadata verbatim, so this round-trips.
_CONTENT_HASH_KEY = "localaiContentHash"


def _machine_body(machine_json: dict) -> dict:
    return machine_json.get("machine", machine_json)


def machine_content_hash(machine_json: dict) -> str:
    """Hash of a machine definition, ignoring the hash stamp itself."""
    doc = copy.deepcopy(machine_json)
    body = _machine_body(doc)
    (body.get("metadata") or {}).pop(_CONTENT_HASH_KEY, None)
    if body.get("metadata") == {}:
        body.pop("metadata")  # stamping created it; it carries nothing
    canon = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def _stamped(machine_json: dict, content_hash: str) -> dict:
    doc = copy.deepcopy(machine_json)
    _machine_body(doc).setdefault("metadata", {})[_CONTENT_HASH_KEY] = content_hash
    return doc


def _get_existing_machines(
    client: httpx.Client, re_url: str | None = None
) -> dict[str, list[dict]] | None:
    """``{name: [{"id", "hash"}, ...]}`` for what the engine holds, or None if unreadable.

    A list per name, because a name held twice is a state worth seeing (see
    `_get_existing_machine_names`), not one to collapse.
    """
    try:
        resp = client.get(f"{re_url or _re_url()}/api/machines", timeout=_INVENTORY_TIMEOUT)
        resp.raise_for_status()
        machines = resp.json().get("machines", [])
    except Exception as exc:  # noqa: BLE001 - the caller decides what to do
        log.warning(
            "reality_bridge.machine_inventory_unreadable",
            re_url=re_url or _re_url(),
            error=str(exc),
        )
        return None
    inventory: dict[str, list[dict]] = {}
    for m in machines:
        inventory.setdefault(m.get("name"), []).append(
            {"id": m.get("id"), "hash": (m.get("metadata") or {}).get(_CONTENT_HASH_KEY)}
        )
    return inventory


def _re_targets() -> list[dict]:
    """Every running engine, not just the selected one (#50)."""
    return resolve_all_bridge_targets()


def import_machines_everywhere(machines: list[tuple[str, dict]], label: str) -> bool:
    """Import (name, json) pairs into every running Reality Engine.

    The bridge used to write through a single resolved target, so on a
    three-engine deployment the localai machines reached one engine and the
    others ran a different corpus — which the universal-vector parity stage
    reported as engine divergence for every event (#50, #46).

    Per-instance results are returned rather than swallowed: a partial fan-out
    is a different situation from a total failure, and reporting them the same
    way is what let the asymmetry sit unnoticed.
    """
    targets = _re_targets()
    if not targets:
        log.warning("reality_bridge.no_targets", label=label)
        return False

    overall = True
    for target in targets:
        re_url = target["re_url"]
        instance = target.get("instance") or "env"
        imported = skipped = replaced = failed = 0
        try:
            with participant_clock.engine_client(
                timeout=_PUSH_TIMEOUT, verify=lane_tls.httpx_verify()
            ) as client:
                existing = _get_existing_machines(client, re_url)
                if existing is None:
                    # Not knowing what is registered is a reason to do nothing,
                    # not a reason to import everything. Logged per instance and
                    # counted against `overall`, so a blind skip cannot pass for
                    # a successful fan-out — the same reporting discipline the
                    # docstring above describes for a partial fan-out.
                    log.warning(
                        "reality_bridge.import_skipped_unreadable_inventory",
                        label=label,
                        instance=instance,
                        re_url=re_url,
                    )
                    overall = False
                    continue
                for name, machine_json in machines:
                    content_hash = machine_content_hash(machine_json)
                    held = existing.get(name, [])
                    # Only a copy localAI stamped is localAI's to replace. An
                    # unstamped copy was loaded by someone else, typically the
                    # engine's own corpus (the regression corpus ships three of
                    # these machines). Replacing it re-interns its test sources
                    # on the PE and duplicates them (regression run
                    # 20260924T165353Z, reset-contract).
                    if held and not any(h["hash"] for h in held):
                        skipped += 1
                        continue
                    if len(held) == 1 and held[0]["hash"] == content_hash:
                        skipped += 1
                        continue
                    try:
                        # Held but different (or unstamped, or held twice): the
                        # engine is running a definition this file no longer
                        # says. Replace it; a name-only check kept an old
                        # definition live until the universe restarted.
                        # Delete first, and never post over a failed delete,
                        # or the name ends up held twice.
                        for entry in held:
                            client.delete(f"{re_url}/api/machines/{entry['id']}").raise_for_status()
                            source_observations.record_removal(
                                "machine", re_url, {"name": name, **entry}, "machine_replaced"
                            )
                        r = client.post(
                            f"{re_url}/api/machines", json=_stamped(machine_json, content_hash)
                        )
                        r.raise_for_status()
                        if held:
                            replaced += 1
                        else:
                            imported += 1
                    except Exception as exc:
                        failed += 1
                        log.warning(
                            "reality_bridge.machine_import_failed",
                            label=label,
                            name=name,
                            instance=instance,
                            re_url=re_url,
                            error=str(exc),
                        )
        except Exception as exc:
            log.warning(
                "reality_bridge.instance_unreachable",
                label=label,
                instance=instance,
                re_url=re_url,
                error=str(exc),
            )
            overall = False
            continue
        log.info(
            "reality_bridge.machines_imported",
            label=label,
            instance=instance,
            imported=imported,
            replaced=replaced,
            skipped=skipped,
            failed=failed,
        )
        if failed:
            overall = False
    return overall


def _write_sensor(sensor_id: str, values: list[float], target: dict | None = None) -> None:
    """Write a sensor value to the bound engine, activating the source on first write.

    Value first, activation second, and never the other way round: activating
    ahead of the write would leave the source active carrying an empty value
    for the width of a round trip, which is the pre-data contribution this is
    removing. Written-then-activated means a source is only ever active while
    already holding data.
    """
    target = target or bind()
    if target is None:
        log.warning("reality_bridge.write_unbound", sensor_id=sensor_id)
        return
    pe_url = target["pe_url"]
    try:
        with participant_clock.engine_client(
            timeout=_SENSOR_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as client:
            r = client.post(
                f"{pe_url}/api/sensors/{sensor_id}",
                json={"values": values},
            )
            if r.status_code == 404:
                log.warning("reality_bridge.sensor_not_found", sensor_id=sensor_id, pe_url=pe_url)
                return
            r.raise_for_status()
            log.debug(
                "reality_bridge.sensor_written",
                sensor_id=sensor_id,
                values=values,
                instance=target.get("instance"),
            )
            activate_sensor_source(client, pe_url, sensor_id)
    except Exception as exc:
        log.debug("reality_bridge.write_skipped", sensor_id=sensor_id, error=str(exc))


def _trigger_push_and_read_routing(target: dict | None = None) -> str:
    """
    POST /api/push → PE assembles vector → RE runs machines → return routing.
    Reads perceptualSpace[7448:7451] to decode generate/rewrite/abort.

    Takes the target the values were written to. Re-resolving here would let a
    resolver-cache expiry decode one engine's routing from a vector written
    into another's — the answer would look normal and be wrong.
    """
    target = target or bind()
    if target is None:
        return "rewrite"
    try:
        with participant_clock.engine_client(
            timeout=_PUSH_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as client:
            deactivate_lapsed(client, target["pe_url"])
            r = client.post(f"{target['pe_url']}/api/push")
            r.raise_for_status()
            data = r.json()
            ps = data.get("step", {}).get("perceptualSpace", [])

            if len(ps) > _OUTPUT_ABORT:
                generate = ps[_OUTPUT_GENERATE]
                rewrite = ps[_OUTPUT_REWRITE]
                abort = ps[_OUTPUT_ABORT]
                session = get_session_context(ps)
                log.info(
                    "reality_bridge.routing_read",
                    generate=round(generate, 3),
                    rewrite=round(rewrite, 3),
                    abort=round(abort, 3),
                    session_rag=session["rag"],
                    session_agent=session["agent"],
                    agent_activity=session["agent_activity"],
                    ai_load_tier=session["ai_load_tier"],
                    global_step=data.get("globalStep"),
                    instance=target.get("instance"),
                )
                if generate >= 0.5:
                    return "generate"
                if abort >= 0.5:
                    return "abort"
                return "rewrite"

            log.warning(
                "reality_bridge.perceptual_space_short", length=len(ps), needed=_OUTPUT_ABORT + 1
            )
    except Exception as exc:
        log.debug("reality_bridge.push_skipped", error=str(exc))

    return "rewrite"


def _trigger_push_and_read_session(target: dict | None = None) -> dict:
    """
    POST /api/push then return the full session context dict. Used by
    push_agent_activity_signal — the caller wants classification + load tier,
    not a single routing decision. Degrades to all-None on bridge failure.
    """
    target = target or bind()
    if target is not None:
        try:
            with participant_clock.engine_client(
                timeout=_PUSH_TIMEOUT, verify=lane_tls.httpx_verify()
            ) as client:
                deactivate_lapsed(client, target["pe_url"])
                r = client.post(f"{target['pe_url']}/api/push")
                r.raise_for_status()
                data = r.json()
                ps = data.get("step", {}).get("perceptualSpace", [])
                session = get_session_context(ps)
                log.info(
                    "reality_bridge.agent_activity_read",
                    agent_activity=session["agent_activity"],
                    ai_load_tier=session["ai_load_tier"],
                    session_rag=session["rag"],
                    global_step=data.get("globalStep"),
                    instance=target.get("instance"),
                )
                return session
        except Exception as exc:
            log.debug("reality_bridge.agent_push_skipped", error=str(exc))
    return _trigger_push_and_read_session_default()


def _trigger_push_and_read_session_default() -> dict:
    """The session context an unreachable bridge degrades to."""
    return {
        "rag": None,
        "agent": {"ever_engaged": False, "tools_ever_used": False},
        "agent_activity": None,
        "ai_load_tier": None,
    }


def _trigger_push_fire_and_forget(target: dict | None = None) -> None:
    """Trigger a PE push without reading the result — used for node signals."""
    target = target or bind()
    if target is None:
        return
    try:
        with participant_clock.engine_client(
            timeout=_PUSH_TIMEOUT, verify=lane_tls.httpx_verify()
        ) as client:
            deactivate_lapsed(client, target["pe_url"])
            r = client.post(f"{target['pe_url']}/api/push")
            r.raise_for_status()
            log.debug("reality_bridge.node_push_ok", global_step=r.json().get("globalStep"))
    except Exception as exc:
        log.debug("reality_bridge.node_push_skipped", error=str(exc))
