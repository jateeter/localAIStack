# Lisp broken-pipe / localAI snapshot-read diagnosis (V0.0.4)

The current re393 run exposed a client deadline mismatch. A read-only GET of LSP `/api/perceptual-simulation/state` transferred 24,471,383 bytes in 4.480s (4.440s before the first byte); localAI used its 1s sensor deadline for it. `/api/machines?summary=true` still transferred 22,170,002 bytes and took 16.627s, so switching to summary alone would not resolve the problem. Health scope status/source reads inherited a 2s mutation deadline. The existing inventory timeout already has a separate 30s budget and is unchanged.

The fix gives only the read-only snapshot endpoints a 30s read-inactivity budget, with connect/write/pool timeouts of 2s. This includes the sources preflight of the roll-up writer; its mutations retain the original deadline. It adds no retry, automatic regrant, TLS downgrade, authority change, endpoint schema change, or Lisp error suppression. Failed reads remain errors; no timeout is interpreted as an empty inventory. Scope warning diagnostics now include exception type, HTTP method and path (not authorization headers or query values), while preserving the never-raises error return even for HTTPX exceptions without an attached request.

## Qualification

`lsp-tls-qualification.json` and `lsp-fixture.log` record a real isolated Lisp TLS listener with a deliberate 1.5s response delay and a 3,015,244-byte synthetic response:

- Old 1s read budget: `ReadTimeout`, then two Lisp SSL/broken-pipe error lines.
- Snapshot budget: HTTP200, complete response/hash, 7,600 state cells and zero new server error lines.

The recorder waits for the abandoned first request's asynchronous failure before starting the successful control, so its delayed error is not attributed to the second request. Elapsed measurements include the recorder's settling waits; they are not pure response latencies. The original production server TLS/authentication path and error logging remain unchanged. No LSP source patch is needed to fix this reproduced client-cancellation cause. This does not establish that every live broken pipe has the same cause.

Pinned dependencies reused from the independently verified #246 environment: the final non-e2e suite passed **447 tests, skipped15**; the final targeted suite passed **130 tests**. Four focused regressions cover budget selection, scope-read failure before any mutation, unchanged mutation budgets, and an HTTPX timeout without an attached request. Targeted and final unit outputs are retained alongside the earlier successful full-suite output.

## Evidence and reproduction

The executed Lisp fixture, Python client and orchestrator are retained exactly as run, including this host's absolute paths to existing public/private certificate files. They contain no private-key bytes. For reuse on another host, copy them and replace the checkout, task and credential *paths*, preserving these original bytes and hashes. The source revision is recorded in `provenance.json`. The fixture binds only loopback on an OS-selected port and stops its own process. It uses existing PKI read-only and does not issue certificates or modify trust.

Raw pre-fix live Lisp logs and bounded Loki responses, failed setup/recorder attempts and sandbox/dependency test failures remain under `.ei-task-runs/engine-read-timeouts-20270101/evidence/` on the originating host. They are preserved rather than replaced by successful results. Only synthetic fixture logs and aggregate public measurements are published here.

Claude owns the Manager#502 live UI window. No container rebuild, live restart, source hot-patch, or deployment of this fix has occurred. After review, coordinate a localAI-only rebuild/restart with Claude; retain the current run first. Then qualify repeated snapshot/scope reads across registered voters and compare fresh Lisp error/Loki streams. Do not attribute a clean deployed window until those observations exist. Historical OpenClaw re-ingestion and dashboard substring false positives are separate observability work.

V0.0.3 remains closed. This is V0.0.4 work and does not close remaining Mosquitto work, domain admission or Manager UI acceptance.

## Host-pressure limitation

Claude reports swap thrashing during the live UI run. Read-only host measurements corroborate 16GiB physical RAM and 23,602.44MiB swap used out of28,672MiB allocated, with extensive compression/swap activity. Manager requests can exceed their10s deadline too. The snapshot-read fix does not eliminate host memory pressure or qualify its resource capacity. No processes were stopped or memory/VM configuration changed. A reviewed deployment and a controlled capacity/response-latency run remain necessary; arbitrary timeout inflation is not a substitute. RSS alone under compression/swap is not a reliable attribution of each process's total memory footprint.

## Claude review correction

Claude's review of cd77518 correctly identified that `/chat` is asynchronous but called `current_health_state()` synchronously. Cold sequential fan-out with the longer read budget could block the API event loop. The handler now awaits `run_in_threadpool(current_health_state)`, matching its existing LLM invocation path. Streaming and non-streaming regressions hold a mock health read blocked in a worker while an event-loop callback runs, assert a different thread identity, then verify context injection and the final response. Both tests fail if the read runs on the event-loop thread. No engine or model is contacted.

After this correction: **449 passed,15 skipped** in the pinned non-e2e suite;37 targeted chat/read-budget/phase2 tests passed. The previous successful and failed results remain retained separately. Live deployment remains pending peer coordination.
