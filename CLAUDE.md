# localAIStack Guidance

Last reviewed: 2026-11-08

See `/Users/johnt/workspace/GitHub/CLAUDE.md` for the integrated application map. Update both this file and the root map when local AI provider responsibilities, bridge endpoints, or runtime composition changes.

## Role

This repo provides local AI/RAG/vector services and a RealityEngine bridge. It should use the active RE/PE endpoints selected by the integrated universe rather than stale hard-coded endpoints.

## Codebase Map

- `services/api/main.py`: FastAPI entrypoint; `serve.py` runs it (uvicorn, TLS when the lane is on) and `healthcheck.py` checks it.
- `services/api/core/lane_tls.py`: the transport profile for every link (README "Lane TLS").
- `services/api/config.py`: runtime configuration.
- `services/api/core/reality_bridge.py`: RE/PE bridge.
- `services/api/core/health_bands.py`, `data/health/health_bands.json`: grade
  the HealthKit bridge's families ok / watch / concern and roll them up, worst
  band wins (pure; no I/O).
- `services/api/core/health_scope.py`: HealthKit scope follower. Run from the
  lifespan every `HEALTH_SCOPE_INTERVAL_S` against each PE, it gives in-scope
  bands slots in `[7600:7632]` and writes the roll-up to `[7574:7578]`.
- `services/api/core/embeddings.py`: embedding support, and `probe_dimension()` (the model's real output size; metadata is not trusted).
- `services/api/core/vector_store.py`: vector store behavior.
- IFRS candidate: `core/domain_evidence.py`, `core/entity_evidence.py` and `routers/domain_evidence.py` implement opt-in authenticated observational source receipts and canonical-checked entity projections. `docs/IFRS_EVIDENCE.md` documents the private manifest/state boundaries. Canonical document heads belong to the OpenClaw document sidecar, not this projection. Explicit synthetic evidence remains isolated from actual entity evidence.
- `services/api/core/collections.py`, `core/reembed.py`, `scripts/reembed.py`: a logical collection is an alias onto `<name>__<model>`, so a collection knows which embedder filled it; changing the model is a lossless migration (build beside, verify retrieval, switch the alias, keep the old). See the README, "Changing the embedding model".
- `services/api/core/topology_builder.py`: topology/graph construction.
- `services/api/core/model_registry.py`: model registry loader; joins model registry
  metadata with the `.env` selection and live Ollama tags.
- `services/api/graphs/`: agent and RAG graph flows.
- `services/api/routers/`: chat, graph, GraphQL, health, models, and RAG routes.
- `services/api/tests/`: API and e2e tests.
- `config/`: dashboards and runtime config.
- `config/models.registry.json`: model registry — the available-model source of
  truth, also read by `scripts/lib/models_registry.sh`.
- `data/<domain>/`: everything domain-specific, one directory per domain.
  JSON (tables, config) at its top level and RAG knowledge documents in
  `data/<domain>/documents/`, all git tracked. Today: `data/health/`
  (`health_bands.json`; `documents/` is the curated health corpus and the
  **default RAG corpus**: `core/rag_seed.py` reconciles it into `localai_docs`
  and `health_docs` at every API start, keyed by source and text hash, so a
  restart adds nothing and hand-ingested documents are never touched;
  `RAG_SEED_ON_STARTUP=false` turns it off). New domains follow the same shape, e.g.
  `data/communityServices/*.json` and `data/communityServices/documents/*`.
- `data/machines/`: localAI's machine definitions (contracted here, not in the corpus).
  `data/machines/generated/` holds one `localai/<domain>_baseline` per accepted domain,
  written by `scripts/generate_domain_machines.py` (never by hand); `config/domain-machines.index.json`
  and `config/domain-machine-slots.json` are its inventory and its stable slot table.
- `models/`: local model assets.
- `scripts/`: operational helpers and examples.

## Key Commands

```bash
make setup
make start
make stop
make health
make query
make agent
make models                    # model registry + installed state
make model-pull ID=<model-id>  # pull a registered model

# Machine contract gates (need a sibling RealityEngine_Machines checkout)
./scripts/validate-machines.sh       # data/machines/*.json vs the canonical schema
./scripts/check_machine_regions.py   # regions vs domains/region-allocation.json
./scripts/generate_domain_machines.py --check  # every accepted domain covered; files match a regeneration
```

## Runtime Contract

- Use the RE/PE endpoints selected from the instance registry when launched by `RealityEngine_CI/startUniverse.sh`.
- Address every engine the instance registry lists (`core/engine_fanout.py`).
  An interaction no engine initiated computes its values once — LLM-derived
  ones included — and writes the same values to every engine; each engine's
  reading is held to parity by `agree()`, divergences reported on `/health`
  (`engine_parity`). An engine that names itself (`X-RE-Instance`) is answered
  alone. The registry wins over a live `RE_URL`/`PE_URL`, which are the
  fallback for a registry-less deployment only (RealityEngine_CI#363).
- **LLM answers are never cached to make engines agree; their drift is recorded.**
  Engine-initiated `/rag/query` and non-streamed `/chat` answers are compared
  across engines asking the same request within `LOCALAI_DRIFT_WINDOW_S`
  (`core/llm_drift.py`), scored with the `engine_fanout` difference metric and
  appended with every engine's full reading to `llm-drift.jsonl` in
  `LOCALAI_STATE_DIR`, alongside broadcast divergences from `agree()`. Read back
  with `GET /observations/drift`; summarised under `engine_parity.llmDrift` on
  `/health`. It is the training corpus for difference-net / near-miss learning
  (RealityEngine_CI#518).
- **localAI is a Lamport clock participant** (`core/participant_clock.py`,
  localAIStack#140, RealityEngine_CI#600 SURFACE_SPEC "The instance clock").
  - Its UUID is `LOCALAI_INSTANCE_UUID`, allocated by CI. Its lock and marks are
    in `$LOCALAI_STATE_DIR/clock`. Unset, the clock is minted per process and
    not persisted.
  - `ClockMiddleware` makes every inbound request a receive and stamps every
    response with `RE-Clock`. A malformed header gets 400.
  - Every engine call goes through `participant_clock.engine_client` /
    `async_engine_client`, which stamp the request and receive the reply. Use
    them for any new engine call. Ollama, Qdrant and Redis are not participants.
  - A broadcast in `engine_fanout.fan_out` is one origin event, which ticks
    `commit`. `engine_parity.causal` on `/health` shows each origin and every
    engine's send and reply.
  - Drift records carry each engine's request clock (`clocks`). `/health`
    reports `clock`.
- Verify environment values against the live instance registry, not just static `.env` defaults.
- The default LLM is `nemotron-3-nano:4b-mlx` (registry id
  `nemotron-3-nano-4b-mlx`), the RealityEngine universe model: the MLX build of
  Nemotron 3 Nano 4B, pulled from the Ollama library (`ollama pull
  nemotron-3-nano:4b-mlx`, Ollama 0.40.5+). The plain `nemotron-3-nano:4b` is the
  GGUF build, runs on llama.cpp and stays registered as `nemotron-3-nano-4b`. It
  calls tools (the agent graph's `bind_tools` works) and thinks by default.
  Ollama refused `format=json` for the family before 0.40.11, so any call of
  ours that needs structured output puts the requirement in the prompt, and
  the PEs omit `format` for it identically across engines
  (RealityEngine_CI `docs/OLLAMA_INTEGRATION.md`, "Structured output").
  `make model-use ID=<id>` switches the model on command: it validates against
  the model registry, pulls it, and writes `LLM_MODEL` (or `EMBED_MODEL` for an
  embedding) to `.env`. `tinyllama-mlx` (2K context, no tools) stays registered.
- **Each role's default model must run on MLX; any other model may run on MLX or ggml** (owner rule, RealityEngine_CI#593, 2026-10-24). Registry entries declare the `runner` they were observed on, `GET /models` shows Ollama's live runner beside it, and `tests/test_embedding_collections.py` fails if a default does not declare `mlx`. The embedding default is `embeddinggemma-2:270m` (768-dim); `nomic-embed-text` runs on ggml and is no longer the default. Vectors from two embedders do not mix even at the same dimension, so changing `EMBED_MODEL` means `make reembed`; a mismatch raises `CollectionMismatch` and is reported by `/health`.
- Models are declared in `config/models.registry.json`, selected in `.env`, and
  installed in Ollama. Check `GET /models` before debugging a model problem —
  it separates "not pulled" from "not registered" from "too big for this host".
  Note this is the *model* registry, distinct from the RE/PE instance registry
  resolved by `core/registry_resolver.py`.
- Keep local AI bridge behavior separate from OpenClaw ACP integration evidence.
- **`data/machines/*.json` are contracted here, not in the corpus.** They are
  registered into the RE at runtime rather than loaded from the corpus, so the
  corpus gates never see them. `docs/MACHINE_CONTRACT.md` records that decision
  and the two CI gates that stand in for those gates: canonical-schema
  validation, and region reconciliation against `region-allocation.json`. They
  write `[7440:7594]`, inside the `localaistack-integration` band reserved for
  them in `RealityEngine_Machines domains/domain-registry.json`. The one
  exception is `ai_load_bridge`'s output at `[272:280]`, a deliberate bridge into
  the corpus AI machine input window. Moving a region is a contract change, not
  an edit.
- **PE sources are declared inactive and activated by their first value.** An
  active source contributes its region to every vector the PE assembles, so
  registering active changes what an engine perceives before any localAI data
  exists. Declaration fans out to every engine; activation follows that
  engine's own data flow. See `core/pe_sources.py`.
- **HealthKit scope is dynamic and the PE is its authority.** Which types flow
  changes through an authorization workflow (Solid pod, Swift bridge,
  OpenCommons PIM). localAI follows add / lock / remove from each PE's
  `/api/integrations/healthkit/status` and never assumes a fixed set of
  measures. A removed measure is absent, not zero. localAI may request a
  resync through the PE; the pod workflow does not. Contract:
  `localHealthkitBridge/docs/INGEST_CONTRACT.md` "Scope and resync".
- **Lane TLS (localAIStack#172, RealityEngine_CI#668).** `RE_TLS_CERT` set means
  the lane is on: the API serves TLS 1.3 with mTLS (`serve.py`), and every link it
  opens (engines, instance registry, Qdrant, Redis, Ollama's TLS front) is TLS 1.3
  presenting its certificate. All of it goes through `core/lane_tls.py`; add no
  client that bypasses it. `docker-compose.tls.yml` is the overlay and
  `scripts/ollama_tls_front.py` the front. Qdrant (rustls) cannot be restricted, so
  on the lane it listens on its container's loopback only and `qdrant-front`
  (nginx, `config/qdrant-front.conf`) serves its ports at the profile, signature
  list included; Redis takes the list from `config/openssl-profile.cnf` through
  `OPENSSL_CONF` (RealityEngine_CI#1062). README "Lane TLS".
- **One interaction, one engine.** `X-RE-Instance: <instance registry id>`
  names the initiating engine; `core/bridge_binding.py` pins it for the whole
  request, so the sensor write, the push, and the perceptual space the response
  is normalized from all belong to that engine. A named engine that is not
  running resolves to nothing — the call degrades to its safe default rather
  than writing to a substitute. Without the header the bridge uses the
  target selected from the instance registry, as before.

## LSP Support

Use Pyright and Ruff for Python/FastAPI, Docker/YAML support for stack files, JSON support for config, and markdown LSP for docs.

## Editing Rules

- Do not commit local model downloads, runtime caches, local data volumes, or secrets.
- Keep bridge endpoint changes tested against live RE/PE health where possible.

## Standing rules

The standing rules are in
`../RealityEngine_CI/docs/ENGINEERING_CONTRACT.md`, which is
authoritative. They are not listed or summarised here, so this file never
falls behind the contract. Read it before changing anything here.
