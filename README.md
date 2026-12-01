# MemChorus

Memory orchestration layer for AI agents that need persistent, intelligent context across sessions and tools.

MemChorus treats memory not as a single store but as a **chorus of distinct sources** — each with different strengths, costs, and semantics. An orchestrator sits in front, deciding where to write and which sources to consult on reads so the agent gets the right context without wasting compute or tokens.

The primary enhancement backend is [MemPalace](https://github.com/MemPalace/mempalace) — a knowledge graph with semantic search connected via MCP protocol — but the system degrades gracefully if MemPalace is unavailable, falling back to local Hermes default files that always work. Other sources (remote APIs, vector stores, note databases) plug in through the `MemorySource` abstract class without requiring changes to the core orchestrator.

### About MemPalace

MemChorus uses [**MemPalace**](https://github.com/MemPalace/mempalace)
([project website](https://mempalace.github.io), licensed under MIT) as its
primary enhancement memory backend.  MemPalace provides a structured knowledge
graph with semantic search, diary journals, and an extensible "wing" model for
organising memories by domain.  It is reached through the MCP (Model Context
Protocol) stdio transport so that MemChorus can treat it as just another
`MemorySource` — pluggable at runtime without compile-time bindings.

MemPalace is **not required** for MemChorus to function.  If the MCP server is
unreachable or the `[mcp]` extra is not installed, MemChorus falls back to
local Hermes default files transparently.  Full attribution and copyright for
the MemPalace project belongs to its authors; MemChorus simply provides the
orchestration layer that routes reads/writes across it alongside any other
registered source.

**Multi-profile isolation:** If you run multiple Hermes profiles, configure a
separate MemPalace database per profile to prevent memory cross-contamination.
Add a profile-specific `mempalace` MCP server entry in each profile's
`config.yaml` pointing to independent paths, for example:
`~/.hermes/profiles/<name>/.mempalace/palace`. Profiles should
communicate via Kanban tasks rather than sharing memory graphs directly.

> ### Known on-disk layout (reader ↔ writer)
> MemPalace's reader (`mempalace/mcp_server`) opens
> `os.path.join(<--palace>, "chroma.sqlite3")` **verbatim** — it never descends
> into a sub-directory (MemPalace's own default leaf is `~/.mempalace/palace`).
> So `--palace` / `MEMPALACE_PALACE_PATH` must point at the **leaf directory
> that directly holds** `chroma.sqlite3` and `knowledge_graph.sqlite3`.
> The real per-profile leaf is `~/.hermes/profiles/<name>/.mempalace/palace`,
> *not* the parent `.../.mempalace` (pointing at the parent makes the reader
> open an empty shell and the corpus is invisible — status/search/KG all read 0).
> MemChorus normalizes a too-shallow `--palace` to the leaf at transport
> resolution, but the config should point at the leaf directly. If the
> parent dir only contains a `palace/` sub-dir with the db, either point
> at the sub-dir, or rely on the reader's automatic rewrite (logged as a
> warning: "Rewrote --palace ...").
>
> ### Migrating an existing installation
> If a profile was initialized back when the writer and reader disagreed about
> the leaf, the corpus is already on disk — it just lives where the *writer*
> put it. Do **not** delete or re-mine from scratch; point the reader at the
> existing leaf:
> 1. **Find the corpus:** the populated `chroma.sqlite3` holds the real
>    embeddings. Search the profile dir:
>    `find ~/.hermes/profiles/<name> -name chroma.sqlite3 -size +0c` —
>    the leaf that actually contains rows is the canonical one (typically
>    `.../.mempalace/palace/chroma.sqlite3`). A 0-byte parent copy is the empty
>    shell; ignore it.
> 2. **Re-point the reader** to that leaf in `config.yaml` — both the
>    `mempalace` MCP entry's `--palace` value *and* any `MEMPALACE_PALACE_PATH`
>    must be the directory that *directly holds* `chroma.sqlite3` (i.e. the
>    leaf), not its parent.
> 3. **Back the config up first:**
>    `cp config.yaml config.yaml.bak.$(date +%Y%m%d-%H%M%S)`.
> 4. **Verify, do not assume:** run
>    `memchorus-doctor --palace-layout --strict` (or
>    `MEMPALACE_PALACE_PATH=<leaf> mempalace status`) — the doctor must
>    report **canonical / PASS** (or `mempalace status` must report the
>    full corpus, N drawers, not "no chroma.sqlite3 yet"). Only then is the
>    profile healed. `--palace-layout` is the one command that reports the
>    configured path, the resolved data file, the branch taken (canonical
>    vs. legacy-leaf fallback) and the row count, and it hard-fails under
>    `--strict` when the data is not at the configured path.
>
> On a **fresh** profile (no data anywhere yet) the reader's auto-normalization
> is a no-op and either shape resolves to the same leaf once MemPalace first
> mines — so nothing to migrate. Migration only matters where a populated
> corpus already exists at one level deeper than the reader expects.

## Philosophy

The design is driven by two questions:

1. **On recall: What is the cheapest way to get the context needed for this decision right now?**
   Not every memory source deserves an equal share of attention. MemChorus ranks results across all available backends, applies relevance scoring tuned to the current query domain, and serves only what matters.

2. **On write: Where should this memory live for future value?**
   A passing thought is different from a permanent preference. Memory characteristics (size, content type, intended longevity) guide placement so nothing sits in the wrong tier for too long.

The system must stay functional even if every enhancement source disappears. The Hermes default memory files (`MEMORY.md`, `USER.md`) form the resilient foundation that keeps an agent alive with core context regardless of what else breaks.

> ### The North Star
> MemChorus is meant to give you the most **human-like memory**: one that lets you make better
> **contextual decisions in real time**, **not repeat work**, stay **efficient**, and **grow** the
> more it is used. That is the shared acceptance bar for all recall and store work — every change is
> judged against the pillar it serves.
>
> It is codified in [`docs/north-star.md`](docs/north-star.md): the four pillars written as
> *observable* behaviors (what "good" looks like, and how you tell it's off), the issue→pillar map
> for the `#136`–`#143` wave, the rule that every fix must state which pillar it advances, and the
> `north-star` triage label. Read it before triaging or reviewing any memory change.
>
> *(Reference: [`#144`](https://github.com/BuboTheWise/MemChorus/issues/144).)*

## High-Level Architecture

![High-Level Architecture](diagrams/images/architecture.svg)

*Diagram source: [`diagrams/architecture.d2`](diagrams/architecture.d2) — edit with D2 to regenerate.*
### Component Summary

| Component | Role |
|---|---|
| `MemorySource` (ABC) | Pluggable backend interface — 8 user-facing methods (`save`, `retrieve`, `search`, `proactive_check`, `proactive_save`, `get_source_info`, `is_available`, `delete`) plus `__init__` |
| `HermesDefaultMemorySource` | Local curated files on disk. Always-available fallback. |
| `MemPalaceMemorySource` | [MemPalace](https://github.com/MemPalace/mempalace) backend via MCP protocol. Knowledge graph, semantic search, diary journals. |
| `MemoryOrchestrator` | Unified facade — registers sources, routes reads/writes, applies scoring, enforces deduplication |
| `RelevanceScorer` | Domain-aware ranking engine with keyword extraction, recency decay (default half-life = 30 days), and cached results |
| `BehavioralTrigger` | Detects decision points in agent interaction streams for proactive memory surfacing |
| `AutoRecallEngine` | Automatically queries relevant memories at detected decision points before the agent acts |
| `AutoStorageEngine` | Captures significant outcomes after actions complete with deduplication guards |
| `BehavioralEnforcementManager` | Wires Trigger → Recall → Storage into a unified pipeline; returns structured results per call |
| `MemoryProfile` | Classification enum guiding smart placement decisions at write time |
| `SessionSearchMemorySource` | Fallback recall via FTS5 full-text search over Hermes session history, surfacing past mistakes/decisions from conversation transcripts |
| `StorageResilience` | Retry-with-backoff and per-drawer isolation layer for ChromaDB/MemPalace saves; prevents transient failures from aborting entire batches |
| `MemPalacePersistentSession` | Long-lived MCP session keeping the server alive across calls to prevent ChromaDB compactor crashes from repeated spawn-and-kill cycles |
| `Orientation` | Session-start recall that injects project context (KG triples + semantic search, limited to 5 items) with 15s cache TTL |
| `WorkflowCompliance` | Automated verification that development lifecycle (branch -> implement -> test -> review -> merge -> push -> install-from-SHA) completed; surfaces compliance gaps as metadata |
| `ProhibitionsManager` | Behavioral guard system — scans agent input before LLM calls, matches trigger keywords against seed + distilled rules, injects [[GUARD]] blocks into system context to prevent self-breaking actions (env corruption, data loss, toolchain breakage) |
| `ProhibitionDistiller` | Auto-creates prohibition guards from observed critical mistakes at runtime: classifies error severity via keyword matching (CRITICAL/LOW), applies cooldown gating (24h default), extracts trigger keywords and emits structured rules via `ProhibitionsManager` |

## How It Works

```
Agent  -->  MemoryOrchestrator  -->  [Hermes Source]  -->  local memory files
                           -->  [MemPalace Source]  -->  knowledge graph + drawers
                           -->  [additional sources...]
```

**On save:** The orchestrator classifies the memory using a `MemoryProfile` heuristic (ephemeral, long-lived knowledge, user preference, relationship graph, large data block, context-sensitive, or auto/default). Each profile carries placement hints that route the write to the most appropriate backend. Duplicate checks run before commit.

![Multi-Wing Routing](diagrams/images/multi_wing_routing.svg)

*Diagram source: [`diagrams/multi_wing_routing.d2`](diagrams/multi_wing_routing.d2) — edit with D2 to regenerate.*

When MemPalace is the active backend, category-aware routing maps writes into distinct wings and semantic rooms. DECISION content lands in `memchorus_decisions/decisions`, LEARNING goes to `memchorus_learning/lessons-learned`, MISTAKE corrections route to `memchorus_learning/corrections`, and untagged content falls back to the general wing. This keeps memory organized by intent rather than flat storage.

### Write Path Detail

![Write Path Detail](diagrams/images/write_path.svg)

*Diagram source: [`diagrams/write_path.d2`](diagrams/write_path.d2) — edit with D2 to regenerate.*
**On retrieve:** Requests hit every available source in parallel. Results are scored using a domain-aware relevance engine that weighs keyword overlap, semantic proximity, and configurable context priorities. Top results surface first with deduplication applied across the combined result set.

### Retrieve Path Detail

![Retrieve Path Detail](diagrams/images/retrieve_path.svg)

*Diagram source: [`diagrams/retrieve_path.d2`](diagrams/retrieve_path.d2) — edit with D2 to regenerate.*
The orchestrator exposes three core operations:

- `save(key, value)` — intelligent write routing
- `retrieve(key)` — single-key lookup with fallback chain
- `search(query, limit, domain)` — cross-source search with relevance scoring

Graceful degradation is built in at every level. If MemPalace is unreachable, the system falls back to Hermes default files transparently. No source failure brings down the whole layer.

### Behavioral Guard Injection Path
 
Before every LLM call, the `on_pre_llm_call` hook fires three sequential phases:
 
```mermaid
sequenceDiagram
    participant Agent
    participant Hook as pre_llm_call Hook
    participant Guard as ProhibitionsManager
    participant Recall as AutoRecallEngine
    participant Distill as ProhibitionDistiller
    participant LLM as LLM API
 
    Agent->>Hook: user_message arrives
    Hook->>Guard: scan_text(user_message, rules)
    alt guard match
        Guard-->>Hook: [[GUARD]] blocks (hard gates)
    else no match
        Guard-->>Hook: clear (proceed)
    end
    Hook->>Recall: query relevant memories by domain
    Recall-->>Hook: scored context results
    Hook->>Hook: compose injected context string
    Hook->>LLM: augmented prompt sent
    Note over Guard,Distill: Guards run FIRST as hard gates before<br/>any soft recall context is composed.
```

**Guard scan:** ProhibitionsManager loads seed rules from `prohibitions.jsonl` plus any distilled rules created at runtime. Input text is scanned against trigger keywords; CRITICAL matches inject `[[GUARD]]` blocks into the prompt — hard gates that block self-breaking actions (environment corruption, data loss, toolchain breakage) rather than soft suggestions that can be ignored.

**Distillation:** When post-action storage encounters a CRITICAL mistake (via MistakeDetector classification), ProhibitionDistiller automatically converts it into an enforceable prohibition rule subject to cooldown gating (24h default) and per-session caps (max 2 new rules) to prevent guard explosion.

### Lifecycle Opt-Out Toggles

The prohibitions system supports granular opt-out controls via the `prohibitions` config block. Individual provisions can be disabled by name using `disabled_provisions`, or the entire system toggled off with `enabled: false`:
 
```yaml
prohibitions:
  enabled: true                        # master toggle (default: true)
  distillation:
    enabled: true                      # enable automatic rule creation from mistakes
    minimum_severity: 3                # only CRITICAL becomes a rule     (default: 3)
    max_rules_per_session: 2           # cap new guards per cycle         (default: 2)
    cooldown_hours: 24.0              # same-pattern cooling window      (default: 24h)
  disabled_provisions:                 # opt-out specific rule names
    - "no_force_pip"                   # example: allow pip --force-reinstall
```

## The Three Memory Surfaces & Pointer Model

MemChorus sits on **three distinct memory surfaces**, each holding a
different *shape* of fact. The surface is a per-fact decision made at write
time — not interchangeable, and not a storage layout.

| Surface | Holds | You see |
|---|---|---|
| **MEMORY** — the host agent's `MEMORY.md`/`USER.md` | standing preferences / rules-of-conduct (short, timeless, always injected) | an ambient fact the agent always has — never a recall hit |
| **DRAWER** — MemPalace drawer layer (the default sink) | verbatim artefacts: tool output, benchmark runs, decisions, long prose | a body in a recall block — inlined if short/relevant, else collapsed to a `retrieve(key=…)` pointer |
| **KG** — MemPalace knowledge graph | rules of state (version pins, conventions, "current X") that change over time | a current value you can query with `as-of` scope and a timeline |

> **The KG surface is opt-in — nothing auto-populates it.** Unlike MEMORY
> (injected every turn) and DRAWER (the default sink on `save()`), the KG is
> written **only on demand, by the agent**, via the MemPalace
> `mempalace_kg_add` MCP tool — `kg_supersede` when a value changes,
> `kg_invalidate` when a fact stops being true. MemChorus does *not* extract
> `subject → predicate → object` facts from `save()`: a KG is worth querying
> only if its facts were deliberately recorded, not auto-extracted from every
> write. This is a **declared design policy** (see
> [`docs/pointer-model.md`](docs/pointer-model.md) §6.5), not an oversight.
> Consequence: an empty `memchorus-recall kg <entity>` — "no facts recorded
> for … yet" — is the **expected default state**, not a broken connection.
> It is deliberately distinct from the *unreachable* KG (which exits `1`),
> per Issue #184.

The pointer model: **a collapsed body is a pointer, not a promise.** Recall
returns a compact locator or a `retrieve(key=…)` pointer rather than inlining
whole bodies, so the full content stays reachable on demand and the token
block stays bounded. A pointer is only safe because the recovery path is
guaranteed — `retrieve(key, fallback="live")` — and a dangling pointer (hard
`None` on a cold-cache miss) is the class of bug the pointer-integrity triad
tracks (#217/#219/#220/#221).

This is the **orientation contract**, not the full spec. The write-time
routing classifier (how a fact is routed to the right surface) and the
recall-loop temporal / task-aware / tunnels/diary/events contracts each live
in their own spec; the pointer-model doc states each contract *once* and links
out. **No contract is written in two places.**

- **Full pointer model + surfaces + extension guide:** [`docs/pointer-model.md`](docs/pointer-model.md)
- **Write-time routing spec** (surface classifier, `routing_kind`, conservative default): [Issue #226](https://github.com/BuboTheWise/MemChorus/issues/226) (board card `t_db50c29c`)
- **Recall-loop north-star spec** (task-aware selection, temporal validity, tunnels/diary/events): [Issues #223 / #224 / #225](https://github.com/BuboTheWise/MemChorus/issues/225) (board card `t_09abc148`)

## Behavioral Enforcement Pipeline

The **BehavioralEnforcementManager** is the runtime glue that turns passive memory lookups into proactive behavior:

![Behavioral Enforcement Pipeline](diagrams/images/behav_pipeline.svg)

*Diagram source: [`diagrams/behav_pipeline.d2`](diagrams/behav_pipeline.d2) — edit with D2 to regenerate.*
Key guarantees from this pipeline:

1. **Pre-decision recall automatically fires** — before planning, before choosing an approach, before making architectural decisions, relevant memories surface without the agent needing to think about querying them
2. **Post-action storage happens automatically** — learnings, mistakes, and significant outcomes are captured immediately rather than relying on the agent remembering to save later
3. **Continuously present in reasoning loops** — memories remain active participants during ongoing work, not passive archives sitting behind a manual query tool

## Architecture

### Data Flow Overview

![Data Flow Overview](diagrams/images/data_flow.svg)

*Diagram source: [`diagrams/data_flow.d2`](diagrams/data_flow.d2)*

### Storage Routing Matrix

| Memory Profile | Primary Target | Fallback | Rationale |
|---|---|---|---|
| `user_preference` | Hermes Default | MemPalace | Local config files ideal for preference storage |
| `long_lived_knowledge` | MemPalace | Hermes Default | Structured KG persists and supports semantic search |
| `ephemeral` | Hermes Default → MemPalace | Either | Cheap-to-write targets tried first |
| `large_data_block` | Hermes Default → MemPalace | Either | Local files handle bulk data efficiently |
| `relationship_graph` | MemPalace | — | Knowledge graph is the natural home for entities/edges |
| `context_sensitive_pref` | Hermes Default | MemPalace | Contextual prefs belong in local config layer |
| `auto` (inferred) | MemPalace → Hermes Default | Either | Content analysis decides; tries semantic first |

## Documentation

MemChorus's engineering documents live in [`docs/`](docs/). The forward-looking set below is the canonical reference for what the project does and how it's built; the others are supporting material.

| Document | Purpose |
|---|---|
| [North Star](docs/north-star.md) | Design philosophy and the principles every change must respect |
| [Three Surfaces & Pointer Model](docs/pointer-model.md) | The three memory surfaces (MEMORY / DRAWER / KG), the pointer model, and the routing / validity / temporal contracts — with `See:` links to the specs that own each rule |
| [Requirements](docs/REQUIREMENTS.md) | Forward-looking functional & non-functional requirements |
| [Specification](docs/SPEC.md) | Behavioral spec: contracts, data flow, lifecycle semantics |
| [Architecture](docs/ARCHITECTURE.md) | System architecture, deployment map, process topology, fault modes |
| [Memory Lifecycle](docs/memory-lifecycle-design.md) | How memory is written, recalled, deduplicated, and decayed |
| [Integration Contract](docs/integration-contract-spec.md) | The hook/transport contract with the host agent runtime |
| [Hermes MemoryProvider](docs/hermes-memory-provider.md) | MemChorus as a first-class Hermes memory provider — orientation/policy vs. MemPalace storage, background prefetch, the MemPalace-down fallback, and the two integration entry points |
| [Lifecycle Analysis (GAP-017)](docs/lifecycle-analysis.md) | Analysis of the lifecycle gap and its resolution |
| [Hook Registration Audit](docs/hook-registration-audit.md) | How hooks are registered and verified at bootstrap |
| [Testing](docs/TESTING.md) · [Benchmarks](docs/BENCHMARKS.md) · [Auto-tuning](docs/AUTOTUNING.md) | Test strategy, benchmark harness, calibration pipeline |
| [Onboarding](docs/ONBOARDING.md) | Contributor setup and the development cycle |

> Internal working notes (per-iteration task state, phase reports, and point-in-time assessments) are kept in the private project vault and are **not** part of this public tree.

## Lifecycle Management

The lifecycle management layer (`LifecycleManager`, `SweepScheduler`, `AuditLogger`) addresses unbounded growth in write-only memory systems. It provides per-profile retention periods, content-assessment-driven eviction with a two-phase soft-delete/archive before hard-deletion, merge-at-write deduplication hooks, and periodic automated sweeps. Lifecycle is opt-in — disabled by default (`enabled: false`), so existing write-only behaviour is fully preserved when you do not activate it.

### Configuration

Drop a `lifecycle` block into `~/.hermes/memchorus_config.yaml`. The nesting below reflects the exact dict structure the orchestrator expects (resolved by `_resolve_lifecycle_config`). Any omitted sub-keys fall back to their defaults:

```yaml
# ~/.hermes/memchorus_config.yaml
lifecycle:
  enabled: true                      # master toggle (default: false)
  sweep_interval_hours: 8            # how often sweeps run (default: 8)

  retention_days:                    # per-profile TTL mapping (§3.1)
    ephemeral: 7                     # short-lived scratch data       (default: 7)
    context_sensitive_pref: 30        # contextual preferences       (default: 30)
    long_lived_knowledge: 180         # persistent knowledge base    (default: 180)
    large_data_block: 30             # bulk data payloads           (default: 30)
    user_preference: null            # never expire                 (default: null)
    relationship_graph: null         # never expire                 (default: null)

  eviction:                          # thresholds for removal (§4.1)
    importance_min: 0.15             # drop memories scoring below  (default: 0.15)
    duplicate_cluster_max: 3        # max identical copies allowed  (default: 3)
    similarity_min: 0.75            # similarity floor for merge   (default: 0.75)

  archive:                           # soft-delete policy (§4.2)
    grace_days: 30                   # days before archival         (default: 30)
    score_penalty: -0.7              # relevance penalty on archive (default: -0.7)

  merge_at_write:                    # pre-save dedup (§5.1)
    enabled: true                    # deduplicate at write time    (default: true)

  audit:                             # structured audit log (§6.4)
    enabled: true                    # emit NDJSON audit entries    (default: true)
    log_path: ~/.hermes/memchorus_audit.jsonl  # output file       (default shown)
    max_entries: 10000               # rotation threshold           (default: 10000)
```

Key behaviour:
- **`enabled: false`** (the default) means zero lifecycle activity — sweeps never fire and memory is purely write-only. Set to `true` only when you want automated sweep/eviction/merge cycles.
- The `retention_days` sub-dict uses profile names that match the `MemoryProfile` enum. Setting a value to `null` means "never expire this category."
- All other keys are optional. Omitted sub-keys silently merge with safe defaults (see `_resolve_lifecycle_config` in `lifecycle_manager.py`).

See [docs/memory-lifecycle-design.md](docs/memory-lifecycle-design.md) for the full specification.

## Agent Quick Start

**If you are an AI agent scanning this repository, use the prompts below to self-serve your installation.** These instructions require no prior workspace knowledge and produce isolated, profile-safe results.

### Prompt 1: MemPalace — per-profile database isolation

```text
Install mempalace-server in the Hermes virtual environment, then create a separate
MemPalace database per profile so memory does not leak between agents.

Steps:
1. /home/user/.hermes/hermes-agent/venv/bin/pip install mempalace>=3.7.0
2. For each profile (at minimum "default" and any named profiles):

     mkdir -p ~/.hermes/profiles/<PROFILE>/.mempalace/palace

3. In each profile's config.yaml, add a mempalace MCP server entry pointing to
   its own database:

     mcp_servers:
       mempalace:
         command: /home/user/.hermes/hermes-agent/venv/bin/python3
         args: ["-m", "mempalace.mcp_server"]
         env:
           MEMPALACE_PALACE_PATH: ~/.hermes/profiles/<PROFILE>/.mempalace/palace

   Example for the default profile:
     MEMPALACE_PALACE_PATH: ~/.hermes/default/.mempalace/palace

4. Verify isolation by checking that each profile can write and read drawers
   independently without cross-contamination.

Key rules:
- NEVER share a .db file between profiles — that is the primary failure mode.
- NEVER modify MemPalace source code to fix consumer problems; the integration
  layer (MemChorus) owns all adapter logic.
- Each profile should use its own `mempalace` MCP server entry, not a shared one.
```

### Prompt 2: MemChorus — install, configure, test

```text
Install MemChorus from the remote GitHub repository into the Hermes virtual
environment with live MCP support and run verification.

Steps:
1. Install from the pushed commit (not local source):

     /home/user/.hermes/hermes-agent/venv/bin/pip install 'memchorus[mcp] @ git+https://github.com/BuboTheWise/MemChorus.git@master'

2. Bootstrap the routing config:

     memchorus-init --profile <PROFILE>

   This creates ~/.hermes/profiles/<PROFILE>/memchorus.yaml with preconfigured
   source routing, skip_mcp set to false for live transport, and MemChorus added
   to plugins.enabled.

3. Verify the import works:

     /home/user/.hermes/hermes-agent/venv/bin/python -c "
     from memchorus.orchestrator import MemoryOrchestrator
     from memchorus.mempalace_memory_source import MemPalaceMemorySource
     orch = MemoryOrchestrator()
     try:
         orch.register_source(MemPalaceMemorySource(name='mempalace'))
         print('MemPalace source registered OK')
     except Exception as e:
         print(f'MemPalace registration failed (expected if not configured): {e}')
     "

4. Run the test suite to confirm installation health:

     /home/user/.hermes/hermes-agent/venv/bin/python -c "import memchorus; print(f'MemChorus {memchorus.__version__} OK')"

Key rules:
- NEVER use pip install -e . in production — that creates non-reproducible paths.
- The [mcp] extra is required for live MemPalace transport. Without it, the
  system falls back to a local JSON cache (functional but degraded).
- Do not patch mempalace or hermes-agent source to fix integration problems;
  all adapter logic belongs in MemChorus.
\`\`\`

## Installation

Requires Python 3.11+. Install from GitHub via pip (recommended for most users):

```bash
pip install 'memchorus @ git+https://github.com/BuboTheWise/MemChorus.git@master'
```

For Hermes agents running under PEP 668 (externally-managed environments), use the virtual environment Python directly:

```bash
/home/user/.hermes/hermes-agent/venv/bin/pip install 'memchorus @ git+https://github.com/BuboTheWise/MemChorus.git@master'
```

**Do not use editable installs (`pip install -e .`) in production or shared environments.** Editable links create local path dependencies that break deployment reproducibility. Only use editable mode during active development of the MemChorus package itself.

### Quick Bootstrap (new in v2.0.01)

Once installed, run the bundled bootstrap command to generate a working
routing configuration in one step — no manual YAML editing required:

```bash
memchorus-init --profile my_agent             # generates ~/.hermes/profiles/my_agent/memchorus.yaml
memchorus-init                                # defaults to $HERMES_KANBAN_PROFILE or "default"
memchorus-init --dry-run                      # preview the generated YAML without writing
memchorus-init -p my_agent -d /opt/data       # custom data directory
memchorus-init --disable-plugin               # do NOT add memchorus to plugins.enabled (default: add it)
```

**Options:**

| Flag | Shorthand | Description |
|---|---|---|
| `--profile <slug>` | `-p <slug>` | Agent/human profile slug. Defaults to `$HERMES_KANBAN_PROFILE` or `"default"` |
| `--data-dir <path>` | `-d <path>` | Absolute data directory. Defaults to `{DEFAULT_DATA_DIR}/<profile>` |
| `--dry-run` | — | Print generated YAML to stdout without writing a file |
| `--disable-plugin` | — | Do NOT add `memchorus` to `plugins.enabled`. Default: `add it` |

The command creates a routing config with namespaced wing maps, sets
``skip_mcp: false`` for live MemPalace transport, and optionally adds
``memchorus`` to your ``plugins.enabled`` list.  Run it once after install
and you are ready.

Verify the import works before using it:

```bash
python -c "from memchorus.auto_bootstrap import _bootstrap; print('OK')"
```

#### Optional Dependencies

MemChorus splits its runtime dependencies into a lean core plus optional extras so that installation plays nicely alongside other packages (especially Hermes base environments with their own Pydantic version).

| Extra | Command | What it adds |
|---|---|---|
| **none** (default) | `pip install memchorus` | Core orchestrator + HermesDefaultMemorySource. MemPalace source falls back to local JSON cache automatically. |
| **[mcp]** | `pip install "memchorus[mcp]"` | Live MCP stdio transport for real-time MemPalace knowledge graph and semantic search. Pins `mcp>=1.29,<3.0` so it coexists with the `mcp 2.0.0` that Hermes base environments already ship. |
| **[dev]** | `pip install "memchorus[dev]"` | Test suite dependencies (`pytest`). |

You can combine extras: `"memchorus[mcp,dev]"` for full development.

**For third-party agents or automated installers:** See [docs/ONBOARDING.md](docs/ONBOARDING.md) for a self-contained installation manual that requires no prior local environment assumptions — covers clean venv setup, MemPalace dependency resolution, config paths and data isolation without implicit workspace knowledge.

#### Version Compatibility Notes

- **Pydantic** is pinned to `>=2.0,<3.0`. This avoids breaking changes that Pydantic 3.x may introduce while remaining fully compatible with Hermes base environments.
- **MCP** (when installed via the `[mcp]` extra) is pinned to `>=1.29,<3.0`. MemChorus' MCP usage is limited to `StdioServerParameters`, `stdio_client` and `ClientSession`, all of which are present in both the 1.29.x and 2.0.x API lines, so the transport works against either. The previous `<2.0` upper pin predated the confirmation that 2.0.x carries those symbols; it also forced a downgrade of any shared venv (e.g. the Hermes runtime) onto MCP 1.29.x during install, silently moving the pin out from under the rest of the stack. The widened range keeps both packages pin-compatible in a single environment.
- If you install MemChorus without the `[mcp]` extra, the MemPalace memory source still works — it uses a local JSON cache as fallback. Install `memchorus[mcp]` only if your environment has a running MemPalace MCP server and you want live connectivity.

### MemPalace backend

For the MemPalace source to connect live, ensure `mempalace-server` is available as an MCP stdio server. Check with:

```bash
which mempalace-server || pipx list | grep mempalace
```

If the server is unavailable at runtime, the MemPalace source falls back to a local in-memory cache automatically — no configuration changes required. Live connectivity tests are gated behind `RUN_LIVE_MCP=1`:

```bash
RUN_LIVE_MCP=1 pytest tests/test_mempalace_mcp_integration.py -v
```

### Hermes MemoryProvider (issue #273)

Beyond the blocking `pre_llm_call` hook plugin (`integrations/hermes/`, name
`memchorus-integration`), MemChorus now also plugs into Hermes as a
first-class **memory provider** — it implements the full
`agent.memory_provider.MemoryProvider` ABC (`integrations/provider/`, name
`memchorus`). From Hermes' perspective MemChorus is just another provider,
like Honcho or Mem0.

The split is deliberate:

- **MemChorus owns orientation & policy** — forced session-start context,
  recall depth, behavioural guards, provenance.
- **MemPalace (or the Hermes built-in files) owns storage** — semantic
  search, knowledge graph, wings, diary.

Key properties (full detail in [docs/hermes-memory-provider.md](docs/hermes-memory-provider.md)):

- **Background prefetch** replaces the blocking ~110 ms pre-decision read —
  `queue_prefetch`/`on_turn_start` dispatch to a worker; `prefetch` only reads
  the already-built slot, degrading to the cached fallback instead of
  blocking the turn.
- **MemPalace-down fallback** — orientation (`system_prompt_block`,
  `prefetch`, `is_available()`) keeps working with MemPalace disabled; writes
  route to whichever store is reachable, so nothing is dropped.
- **Coexistence, not replacement** — MemPalace is never disabled; MemChorus
  wraps it and degrades (not fails) when it is absent.
- **Verified** — `tests/test_memory_provider_contract.py` (44 tests) runs
  every ABC method against the *real* Hermes base class, including two full
  session-lifecycle simulations.

## Usage Examples

**Basic instantiate and register the built-in sources:**

```python
from memchorus.orchestrator import MemoryOrchestrator
from memchorus.hermes_memory_source import HermesDefaultMemorySource
from memchorus.mempalace_memory_source import MemPalaceMemorySource

orch = MemoryOrchestrator()

# Register the built-in backends (not auto-registered on instantiation)
orch.register_source(HermesDefaultMemorySource('hermes_default'))
mp_ready = True
try:
    orch.register_source(MemPalaceMemorySource(name='mempalace'))
except Exception:
    mp_ready = False  # graceful fallback — MemPalace is optional

# Simple key-value (routed to best available source automatically)
orch.save('user/pref/theme', 'dark_mode')
result = orch.retrieve('user/pref/theme')

# Structured data saves with deduplication check
orch.save('project/memchorus/status', {'phase': 'alpha', 'builds_last_week': 12})

# Cross-source search with domain hints
results = orch.search('recent memory changes', limit=5, domain='code')
for r in results:
    print(r['source'], r['key'], r['score'])
```

**Hermes plugin mode (auto-registered sources):**

When MemChorus is enabled as a Hermes plugin (`hermes_mcp_memchorus`), the orchestrator auto-registers `hermes_default`. If live MCP tools are reachable, `mempalace` joins automatically — no manual wiring needed. Install via:

```bash
/home/user/.hermes/hermes-agent/venv/bin/python3 -c "
import importlib; spec = importlib.util.find_spec('memchorus.hooks')
if spec: print('Module memchorus.hooks found OK')
"
```

**Registering additional sources:**

```python
from memchorus.memory_source import MemorySource

class MyCustomSource(MemorySource):
    def __init__(self, name: str, config: Optional[Dict[str, Any]] = None):
        self._name = name
        self._config = config or {}
    
    def save(self, key, value): ...
    def retrieve(self, key): ...
    def search(self, query, limit): ...
    def proactive_check(self): ...
    def proactive_save(self): ...
    def get_source_info(self): ...
    def is_available(self): ...

orch.register_source(MyCustomSource())
```


## Adding New Sources (including other MCP servers)

The design is built for extensibility from day one — no architectural changes required to support additional memory backends:

```python
from memchorus.memory_source import MemorySource

class MyMCPServer(MemorySource):
    def __init__(self, name: str, config: Optional[Dict[str, Any]] = None):
        self._name = name
        self._config = config or {}
        
    def save(self, key, value): ...
    def retrieve(self, key): ...  
    def search(self, query, limit): ...
    def proactive_check(self): ...
    def proactive_save(self): ...
    def get_source_info(self): ...
    def is_available(self): ...

orch.register_source(MyMCPServer('mcp-server'))
```

The `MemorySource` abstract class defines 8 user-facing methods plus `__init__`. Implementing all of them gives the orchestrator maximum routing flexibility — if you only need read/write/search, provide no-ops for the rest. The orchestrator handles routing, scoring, and deduplication automatically for any registered source regardless of origin. Whether it hits a local file, an MCP server, or a remote API, the integration path is identical. No config files to patch, no build artifacts to recompile.

## Testing

```bash
# Full suite (live MCP tests skipped by default)
pytest -v

# Include live MCP connectivity verification
RUN_LIVE_MCP=1 pytest -v
```

The test suite covers relevance scoring, graceful degradation when sources are down, profile isolation boundaries, orchestration logic, and end-to-end MCP failure recovery across 101 test files with **1,585 collected tests**.

### Benchmark Metrics (v1.7.0+)

Quantitative performance measurement for each memory backend:

```bash
python -m pytest tests/test_memchorus_benchmark.py -v --tb=short
# Output lands in /tmp/memchorus_benchmark_results/
```

Produces timing benchmarks, content accuracy scores and failure-mode test results per source. Run before and after changes to prove improvement or regression. Full methodology in `docs/TESTING.md`.

### Iterative Improvement Cycle

See `docs/IMPROVEMENT-CYCLE.md` for how benchmark data feeds back into targeted fixes rather than speculative changes. Each cycle records measurable before/after metrics stored in MemPalace for cross-session recall.

### CI/CD Pipeline

GitHub Actions runs the full test suite against Python 3.11 and 3.12 on every push to `master` and on all pull requests:

```
Push / PR ──► GitHub Actions workflow (ci.yml)
                    │
                    ├── Set up Python 3.11 ──► pip install deps ──► pytest
                    ├── Set up Python 3.12 ──► pip install deps ──► pytest
                    │
                    └── Green matrix? ✓  Red matrix? ✗ (PR blocked)
```

## Design Principles

- **Memory as a chorus** — multiple distinct voices, each with strengths. The orchestrator blends them into a single coherent experience.
- **Resilience by default** — loss of any enhancement source never takes down an agent. Hermes default memory is always there.
- **Cost-aware optimization** — retrieval and storage decisions consider real-time overhead so memory stays cheap to query and write.
- **Extensibility** — new sources plug into `MemorySource` without changing the orchestrator or existing voices.

## For OpenClaw Agents

Drop the package into your project's `PYTHONPATH` or install via `pip`. The orchestrator works identically — just register whichever memory backends are available in your environment and let MemChorus handle intelligent routing, scoring, and fallback:

```python
from memchorus.orchestrator import MemoryOrchestrator
from memchorus.hermes_memory_source import HermesDefaultMemorySource

orch = MemoryOrchestrator()
orch.register_source(HermesDefaultMemorySource('hermes_default'))
# Add more sources as needed:
# orch.register_source(MemPalaceMemorySource(name='mempalace'))
```

## Status


### v2.0.81 (current — 2026-11-30)
- **Release cut at master head `c62d8f4` closing the v2.0.70 → master release gap (Issue #342).** Every post-2.0.80 commit is now documented and shipped under one tag, and tag-push release automation is in place (`.github/workflows/release.yml` builds the sdist + wheel, opens a GitHub Release with the changelog excerpt, and uploads the artifacts). **Added:** post-restore re-provisioning + session-start orientation (Issue #284 Issue B) so a restored profile re-provisions its sources on session start and reads its orientation text from the profile home via `profile_home`; cross-profile wing-isolation write guard (GH-#304 / GH-#307) — a named profile's palace carries a detection + `logger.warning` guard at the `add_drawer` write boundary for foreign wings (detection only, never blocks) with `wing_orphans` surfacing orphaned wings (GH-#305 / GH-#318); and MemPalaceMemorySource config-first palace root (GH-286) resolving the palace root config-first through the canonical `profile_home()` resolver. **Fixed:** per-profile kg-path resolution (GH-#298 / #299 / #300) — `doctor fix --kg-path`, the doctor probe, and `recall --kg-path` all resolve the KG path per-profile through `profile_home`, removing the last dev-checkout absolute path from the read path; wing_map keys pinned with the profile prefix (GH-297) so `wing_map` keys by `wing_<name>` per profile and stores its path under `profile_home`; CLI shebang / Windows path / env handling (#306 / #308 / #309); the sync_turn thread leak (GH-#311) so long sessions no longer accumulate detached threads; the recall-degrade contract (GH-#312) so recall failures degrade loudly (explicit `degrade` reason + doctor probe E) instead of returning an empty result silently; the search limit clamp (GH-#315 / GH-#326); pointer-key resolution + probe (GH-330 / #332, GH-331 / #333); the hermes_home boundary (#334) + HOME isolation (GH-324); the doctor interpreter pin (GH-323); bootstrap `routing.source` (GH-325); and plugins.enabled boolean coercion (#335 / #344) so a string `"false"` no longer truthy-evaluates to enabled. **Changed:** removed the `pyproject` pin and the pytest `-n auto` xdist setting (Issue #343 / #345) so the suite runs single-process and deterministic across Linux + Windows, with `test_surface_routing` and the bootstrap-routing suites pinned to run under the routing surface; the Behavioral Enforcement Spec + Requirements are now in-repo reference docs. **Tests:** new / extended suites for every fix above (state_migrate GH-#313, wing_isolation + wing_orphans, pointer-key resolution + probe, hermes_home boundary, HOME isolation, recall-degrade, search-limit clamp, plugins.enabled coercion) plus CI hermeticity fixes for Windows. Bumps `__version__` 2.0.80 → 2.0.81 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.80 (2026-11-10)
- **Per-profile state inventory & one-time migration (Issue #283):** two new import-safe, never-raising modules. `memchorus.state_inventory` is the single source of truth for every file/directory a profile reads or writes: `inventory_for_profile()` enumerates the full state set (config, prohibitions, memories, hit-rate, feedback, palace, tuning, checkpoints, working state, legacy), `backup_paths_for_profile()` returns only the in-`$HOME`, out-of-`HERMES_HOME`, non-secret, existing paths with parent/child dedup — this is the `MemoryProvider.backup_paths()` implementation, so the detector no longer double-walks the filesystem. `outside_home_entries()` feeds the `--migration` preflight with the paths Hermes cannot preserve (reported, never silently dropped), and `expand_portable_path()` gives `${env:VAR}` / `${VAR}` / `~` parity with Hermes's config loader so a portable `--palace ${HERMES_HOME}/.mempalace/palace` resolves identically in both. `memchorus.state_migrate` performs the one-time move of legacy state (`~/.mempalace/<profile>`, `~/.memchorus.yaml`, `~/.memchorus-data/prohibitions.jsonl`) into the profile home, rewrites the config's `data_dir`/`mempalace_home`, is idempotent via a `state_migrated.json` marker, supports `dry_run`, and preserves a conflicting source as `.bak`. New suites `tests/test_state_inventory.py` (16 tests) and `tests/test_state_migrate.py` (18 tests) cover the inventory filters, the `--migration` preflight, portable-path expansion, and the migrate happy-path / idempotency / dry-run / preserve / config-rewrite / never-raises contracts. Bumps `__version__` 2.0.79 → 2.0.80 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.79 (2026-11-09)
- **Cross-profile wing isolation (Issue #286):** a named profile's MemPalace palace should only carry wings that profile's own MemChorus instance writes, but a bare project slug (`aletheia`) — belonging to *no* profile's namespace — was leaking into a profile-scoped palace. The fix adds detection and observability across three surfaces, without changing write semantics: (1) **`wing_isolation.py`** — a new pure classifier: `audit_palace_wings()` reports every foreign wing as either `cross-profile` (owned by a known sibling profile, e.g. `wing_grok` inside cthugha's palace) or `out-of-namespace` (a bare slug no profile owns), and `classify_wing()` gives the write path a single-wing verdict. A `wing_<name>` owned by the active profile and the shared `memchorus_*` family are in-namespace; the shared `default` profile is unscoped and legitimately holds any wing. (2) **Write-boundary guard** — `_McpClient.add_drawer` now fires a `logger.warning` *at the moment of a foreign write on a named profile* (detection only — the write is never blocked, and a classifier error can never break the write). The shared `default` profile stays silent for any wing. (3) **`install doctor`** — a new 12th check, `check_wing_isolation`, wired into `run_checks` and exposed via `--wing-isolation` / `--strict`: foreign wings surface as WARN by default (human review), and under `--strict` a *cross-profile* misroute — the unambiguous kind — is promoted to FAIL, while an out-of-namespace bare slug stays WARN (it cannot be told from a legitimate shared wing by string shape alone). New suite `tests/test_wing_isolation.py` (24 tests): pure classifier, write-boundary guard (real `add_drawer` body, only `call_tool` stubbed), and doctor status-decision (PASS/WARN/FAIL). Bumps `__version__` 2.0.78 → 2.0.79 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.78 (2026-11-09)
- **Per-profile prohibitions default path + atomic replace + advisory lock (Issue #268):** builds directly on the canonical `profile_home()` resolver from Issue #267 so that every profile owns its own `prohibitions.jsonl`, and hardens the persistence layer against torn writes. Three changes land in `src/memchorus/prohibitions.py`: (1) **Per-profile default path** — with no `data_dir` override, `ProhibitionsManager.file_path` now resolves to `profile_home() / "data" / "memchorus" / "prohibitions.jsonl"`. The default profile lands under the base Hermes tree (`<root>/data/memchorus/prohibitions.jsonl`); a named profile (``$HERMES_PROFILE`` or a ``$HERMES_HOME`` already scoped to ``…/profiles/<name>/``) nests under ``<root>/profiles/<name>/data/memchorus/…``. The old dev-checkout absolute path (``…/workspace/Code/MemChorus/data/…``) and the legacy ``~/.memchoris-data`` / ``~/.memchorus-data`` dot-dir fallbacks are removed from the default resolution — the location is derived purely from the active profile, so running the suite and the operator's real home are never polluted. An explicit ``data_dir`` still takes precedence. (2) **Atomic replace** — ``save()`` writes a sibling ``.tmp`` in the same directory (guaranteed same filesystem), then ``os.replace()``s it onto the target: a crash mid-write can never leave a partial file, and the target inode is swapped (a real rename, not a truncate-in-place). No stray ``.tmp`` remains after a clean save. (3) **Advisory file lock** — ``save()`` takes an exclusive advisory lock, ``load()`` a shared one, so concurrent ``save()`` calls serialize and the surviving file is always one complete, valid JSONL payload. The lock is a thin ``fcntl.flock`` (POSIX) / ``msvcrt.locking`` (Windows) contextmanager with **no new runtime dependency** and a non-reentrant design (the seed path ``load() → _seed_defaults() → save()`` releases the shared lock before the nested exclusive save, so it cannot self-deadlock). Windows constants use the real CPython `msvcrt` API surface (`LK_LOCK`, `LK_RLCK`, `LK_UNLCK` — see `PC/msvcrtmodule.c`; the CRT header names `LK_UNL` / `LK_NLCK` do not exist in the Python API and were the first cause of the Windows CI failure). New suite ``tests/test_prohibitions_per_profile.py`` (15 tests): per-profile default-path resolution for default + named profiles, no dev-checkout fragment in the default, no legacy dot-dir fallback in source, save-atomicity (no `.tmp`, inode changes, valid JSONL, round-trip), and concurrent-writer completeness. Bumps ``__version__`` 2.0.76 → 2.0.77 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.76 (2026-11-09)
- **Single canonical per-profile config resolver (Issue #267):** under ``hermes -p <name>`` (and the Kanban dispatcher), ``$HERMES_HOME`` already points at ``…/profiles/<name>/`` while ``$HERMES_PROFILE`` is often unset. The legacy resolvers then built ``hermes_home() / "profiles" / <HERMES_PROFILE or default> / "config.yaml"``, which — because ``hermes_home()`` was already the profile dir — produced a *double-nested* path (``…/profiles/<name>/profiles/default/config.yaml``), silently ignored ``memchorus.*`` settings, and keyed the calibration registry as ``default``. This introduces one canonical resolver in ``hermes_home.py`` — ``active_profile_name()`` / ``profile_home()`` / ``profile_config_path()`` — that (a) honours a ``$HERMES_HOME`` already scoped to a per-profile directory, (b) derives the profile name from the path when it lives under ``profiles/<name>/``, and (c) falls back to ``$HERMES_PROFILE`` then ``default``. Every consumer (``hooks.py``, ``auto_bootstrap.py``, ``auto_init.py``, ``hit_rate_tracker.py``, ``hermes_memory_source.py``, ``session_search_memory_source.py``, ``orchestrator.py``, ``calibration_engine.py``, ``recall_cli.py``) now routes through it, with the precedence documented in the module docstring. The multi-profile-gateway caveat (a process-global / env switch is insufficient when one process serves many profiles — Hermes' ``ctx_bound()`` ContextVar is the intended mechanism) is recorded as a follow-up note. New suite ``tests/test_hermes_home.py`` (32 tests, incl. the ``hermes -p`` no-double-nest regression). Bumps ``__version__`` 2.0.75 → 2.0.76 (dual-digit patch per X.Y.ZZ convention; version-sync ``__init__.py`` / README / ``setup.py`` / ``pyproject.toml`` passes).

### v2.0.75 (2026-11-09)
- **Sanctioned deselect for the Issue #272 e2e suite in a bare CI environment (Issue #272, CI hardening):** the v2.0.74 e2e suite `tests/test_272_pre_tool_call_gate_e2e.py` (9 tests) drives the real Hermes host chain (`hermes_cli.plugins` / `model_tools`). On a host that *has* the checkout the suite runs and passes, but on a bare CI runner where the host chain is not importable, all 9 tests marker-skip (`@unittest.skipIf(hermes_plugins is None)`) and the suite's own #183 all-skipped gate then flags the 100%-skipped module as an offender — failing the pipeline for an environment that simply lacks the host, not for a broken test. This adds a sanctioned deselect in `tests/conftest.py::pytest_collection_modifyitems` that follows the existing #168 / #197 / #239 precedent: a new `_gh272_e2e_ready()` probe mirrors the suite's **own** availability decision — it imports the sibling `test_272_pre_tool_call_gate_e2e` module and reads its `hermes_plugins` flag, exactly as the module's `skipIf` does — so the deselect/skip decision is 1:1 and immune to the #269 HOME-hermeticity redirection that would otherwise mislead a `~/.hermes/hermes-agent` path check. When the host chain is absent the module is deselected at collection (contributes zero reports → "not selected" → #183 gate-exempt); when present (local dev / canonical re-proof) the 9 tests are collected and run normally. Verified both paths: host-present → 9 passed; host chain import-blocked → 9 deselected, exit 5, no gate failure. Bumps `__version__` 2.0.74 → 2.0.75 (CI hardening; dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.74 (2026-11-09)
- **Behavioral guards as hard tool-call gates — end-to-end test + block-action contract (Issue #272):** since v2.0.70 the `pre_tool_call` hook (issue #264) mapped a severity-3 guard match onto a `{"action": "block", …}` directive, but no test proved the directive actually *short-circuits host dispatch* and no doc pinned the contract. Two things land: (1) a new e2e suite `tests/test_272_pre_tool_call_gate_e2e.py` (9 tests, RED→GREEN) that runs the real host chain — `handle_function_call` → `resolve_pre_tool_block` → `invoke_hook` → `MemChorusHooks.on_pre_tool_call` → `ProhibitionsManager.scan_tool_call` — with the tool handler registered on the real `tools.registry` as a sentinel. The host-contract half proves a block directive prevents execution and the veto message (with guard id) becomes the tool result; a messageless block is ignored (contract invariant); a no-directive call executes. The MemChorus half proves a severity-3 rule blocks a real dispatch, the seeded default rule vetoes in-place venv installs, a non-matching call proceeds, `prohibitions.enabled:false` disables the gate, severity-2 routes to the approval directive, and a guard error degrades to allow. Only the orchestrator singleton is mocked — the manager, hooks, plugin hook registry, registry dispatch, and block-directive resolution are all real. (2) `docs/guard-block-contract.md` — the AC3 deliverable: the full dispatch chain, the directive→host-action mapping table (block → no execution + veto result; approve → human gate; None → normal dispatch; guard error → allow), the six pinned contract invariants, the message format, and the test coverage map. The harness sentinel also fixes a latent handler-signature contract: `tools/registry.dispatch` calls `handler(args, **kwargs)` with `args` positional, so gate harnesses must accept it. Bumps `__version__` 2.0.73 → 2.0.74 (test + docs; dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.73 (2026-11-07)
- **Honest-outcome deduplication (Issue #263):** the auto-storage dedup gate in `auto_storage_engine.py` could drop a *newer* fact while still reporting `saved=True`. When a fresh capture was Jaccard/containment-similar to a recent one, `_check_dedup` returned the older key and the engine returned `reason: "merged_into_existing"` with **no write** — the incoming correction never landed, yet callers branched on `saved`. Worse, the dedup cache was seeded unconditionally, so a failed save was still recorded as "seen" and a corrected retry inside the window was swallowed twice. The gate is now honest about every outcome: a capture is classified **identical** (case/whitespace-normalized re-capture → suppressed, `reason: "deduped_identical"`) vs **a near-duplicate correction** (any genuine wording change → *persisted under a fresh key* as the newer fact, `reason: "superseded"`). `_check_dedup` now returns `{key, identical, jaccard, containment}` so the caller decides suppress-vs-persist instead of the engine silently merging. The dedup cache is seeded **only on successful persistence**, so a `failed` save no longer poisons corrected retries. The retired `merged_into_existing` label is gone; `reason` now reports `written` (fresh capture), `superseded` (correction displacing an older capture), `deduped_identical` (echo), or `failed`. Consumers (`hooks.py`, `enforcement_manager.py`) read `reason` generically and need no change. New suite `tests/test_issue_263_dedup_honest_outcomes.py` (5 RED→GREEN regression tests across the AC matrix) and one assertion in `tests/test_auto_storage_engine.py` re-locked to the honest label. Full local suite green; OPSEC two-tier gate (313 files) exit 0, 0 hard-PII hits in the touched files. Bumps `__version__` 2.0.72 → 2.0.73 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.72 (2026-11-07)
- **ProhibitionDistiller guard-explosion fix (Issue #266):** three defects closed. (1) A fresh `ProhibitionDistiller` instance was constructed on every `on_tool_save`, so the per-session guard cap and the 24-hour cooldown never accumulated — five near-identical self-break saves now yield **one** guard instead of five (`hooks.py` caches a single instance per orchestrator session via `_get_session_distiller()` and `on_session_start` calls `reset_session()` to rebase the counters/cooldown at each new session). (2) `ProhibitionsManager.add_rule()` deduplicated by rule UUID, so semantically identical guards (same `trigger_keywords` + condition stem) accumulated indefinitely — dedup is now semantic via a trigger+condition fingerprint. (3) `SELFBREAK_KEYWORDS` was too generic and a bare self-break keyword promoted guards to CRITICAL with no signal that anything actually failed — CRITICAL promotion now also requires an explicit failure signal (`_has_failure_signal()`), and the keyword list is tightened so benign save text is rated LOW. New targeted tests: session-reuse (one distiller per orchestrator across repeated saves), semantic-dedup (near-duplicate rules collapse, distinct rules survive), failure-signal gating (benign → LOW, real failure + self-break → CRITICAL), and cap/cooldown enforced across multiple `distill()` calls on a single instance. Bumps `__version__` 2.0.71 → 2.0.72 (dual-digit patch per X.Y.ZZ convention; version-sync gate across `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.71 (2026-10-29)
- **`memchorus-recall retrieve <key>` subcommand (Issue #253):** the in-process `retrieve()` / `retrieve_with_source()` orchestrator resolver — which the injected `read it: retrieve(key='…')` recall directive named but no CLI tool surface actually exposed — now has a dedicated `memchorus-recall retrieve <key>` entry point. `--json` emits the provenance form (`key` / `content` / `source_name`) for `jq`; `--profile` scopes to a specific Hermes profile (defaults to `$HERMES_PROFILE` or `default`). Exit codes follow the established CLI convention: 0 resolved (body on stdout), 1 miss (cold-cache or never-saved, re-fetch hint on stderr), 2 pipeline unreachable or usage error. The C13b gist hint now names the subcommand as the reachable handle; `hooks.py` and `orchestrator.py` pointer-recognition accept the new form so the C13 liveness gate continues to classify pointer entries correctly. New test suite `tests/test_recall_cli_retrieve.py` (in-process glue + real-subprocess hit / miss / no-orchestrator acceptance per spec AC) and `tests/_recall_cli_retrieve_child.py` (child-process driver isolating the CLI's own import / registration from pytest state); five existing test files updated to the reachable-handle assertion form. Bumps `__version__` 2.0.70 → 2.0.71 (feature; dual-digit patch per X.Y.ZZ convention; version-sync gate across `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

### v2.0.70 (2026-10-11)
- **Windows CI fix for the #239 reap test (Issue #239, PR #244):**

### v2.0.69 (2026-10-11)
- **MCP coprocess orphan reap (Issue #239, PR #243):** the stderr-filter wrapper built by `MempalaceMemorySource._filter_command` spawns `mempalace.mcp_server` as a child and blocks on its stderr; when the Hermes host SIGTERMs the *wrapper* (session end, unhandled exception, or process-group teardown) the wrapper used to die before its child and orphan the `mcp_server` coprocess. The orphan keeps holding file descriptors on `~/.mempalace/palace/chroma.sqlite3`, and because the wrapper is re-spawned for every MemPalace session the orphans accumulated (issue #239 captured 324 open FDs). The fix now starts the child with `start_new_session=True` (process-group isolation) and registers SIGTERM / SIGINT handlers plus an `atexit` hook that reap the group in order — `terminate()` → wait 5 s → `os.killpg(SIGTERM)` → `os.killpg(SIGKILL)` → wait — so a host-side SIGTERM against the wrapper can no longer leave a live `mcp_server` behind. The `killpg` call is guarded with `hasattr(os, 'killpg')` so the wrapper degrades gracefully on platforms without POSIX process groups. New inter-process regression test `tests/test_mcp_coprocess_reap_on_sigterm.py` (real `SIGTERM`, not mock-based) proves the pair: the child survives at the pre-fix base (RED) and is reaped within the grace window at this head (GREEN), re-confirmed independently at exact SHA by VERIFY t_a30433b5. Full suite green on all Linux CI legs (only pre-existing live-LLM flake); OPSEC clean. Bumps `__version__` 2.0.68 → 2.0.69 (bug-fix; dual-digit patch per X.Y.ZZ convention; version-sync gate passes).

### v2.0.68 (2026-10-10)
- **Live recall-eval gate wired to the #238 seam (review task t_5bbab79d, PR #242):** `eval/run_recall_gate.py` (rerank-recall-eval-gate v1.1.0) now runs the fixed 12-query set against the *live* MemPalace MCP surface instead of the `call(q)` stub, and a start-of-run probe round-trips a cold key through `retrieve(key, fallback="live") -> _refetch_live` to prove end-to-end that the #238 read path is wired (attribute presence + MCP liveness + corpus probe) before any metric is reported. Fixes a latent direction bug: the Sept harness named the RelevanceScorer's relevance "mean_distance" and gated it lower-is-better, which happened to pass because the same query set was both baseline and current; the gate now uses the raw MCP `score` (cosine similarity [0,1]) and correctly gates HIGHER-is-better (consistent with MCP's `max_distance` semantics). Adds `false_positive_count` / `false_positive_rate_neg` as a third gate metric — a negative-control query is a false positive iff it returned ANY raw hit at the headline k, so the corpus can no longer fabricate drawers for out-of-domain queries. `hit_rate@5` and `hit_rate@10` are both reported, the baseline file `eval/baseline_2026-10-09.json` is committed, and `--baseline high` (synthetic strict baseline: zero_hit=0, mean_distance=1.0, fp=0) is the negative control that guarantees the gate can fail. Gate exit codes: 0 PASS / 1 REGRESSION / 2 LIVE_DOWN / 3 SEAM_NOT_WIRED. Bumps `__version__` 2.0.67 → 2.0.68 (feature; dual-digit patch per X.Y.ZZ convention; version-sync gate passes).

### v2.0.67 (2026-10-08)
- **Live-refetch wiring (Issue #238, PR #241):** the recall directive in `hooks.py` has told the agent "re-fetch the live source before treating it as absent" since v2.0.60, but `MemPalaceMemorySource._refetch_live()` was a no-op (returned `None`) and no production caller passed `fallback="live"` — the directive was unreachable dead code. This release gives `_refetch_live` a working default (calls `self.search(key, limit=1)` and returns the first hit's body, or the miss-sentinel when the live search is exhausted) and wires the orchestrator's `retrieve()` / `retrieve_with_source()` to pass `fallback="live"` when the source exposes the seam. Two new tests in `tests/test_retrieve_pointer_contract.py` (cold-cache→live-hit returns body; cold-cache→live-exhausted returns sentinel) pin the fix against the real implementation, not the monkeypatched seam. The two test files that disagreed on the stub seam are now aligned. Bumps `__version__` 2.0.66 → 2.0.67 (bug-fix; dual-digit patch; version-sync gate passes).

### v2.0.66 (2026-10-05)
- **install_doctor: data-directory check now resolves through the palace layout resolver (Issue #235, PR #237):** `check_data_directory` no longer hard-codes `~/.mempalace` — it delegates to `palace_data_dir` so profile-scoped installs report on the data directory actually in use instead of a canonical global path that false-FAILs in profile installs. The global (non-profile) fallback is preserved, and the check's missing-directory hint is rooted at the profile store. A new regression test real-cross-checks the delegation (RED 6f/1p → GREEN 7p at the same head, independently reconfirmed by VERIFY t_a5d603f7). All six CI checks pass; OPSEC clean. Bumps `__version__` 2.0.65 → 2.0.66 (bug-fix; dual-digit patch per X.Y.ZZ convention; version-sync gate passes).

### v2.0.65 (2026-10-05)
- **Pillar 3 — Tunnels / Diary / Events reserved augmentation slots (Issue #225, PR #234):** a deterministic, *additive* augmentation channel that reserves slots inside the recall K-budget for three MemPalace cross-project sources — tunnel bridges crossing into a different domain, diary entries of kind `synthesis` / `project_start` / `post_action`, and coordination events of kind `review` / `handoff` / `integration` (or text referencing a `correlation_id` / `patch.ready` / artifact id). Reserved items never enter the pillar-1 weighted score and never displace ranked items by out-scoring; they only reduce the slots available to the main ranked set (spec §6.2 additive, §6.3 shared budget). The cap is the union across all three sources, bounded by K. Section layout per spec §6.3: `[BRIDGE/<domain>]` / `[SESSION LOG]` / `[COORDINATION]`, each item stamped with `source` + `provenance` + `reserved=True`. Graceful degradation (spec §6.7): a missing fetcher, an absent orchestrator, or a per-source fetch failure yields an empty reserved list — the channel never propagates an error and also works where pillar-1 `select()` is not yet present. Engine wiring: `AutoRecallEngine` gains `reserved_slots_headroom(explicit)` and `augment(task, fetcher, explicit)`, both reading the shared `RECALL_CONFIG` root and neither raising. New module `src/memchorus/augmentation.py`. Tests: `tests/test_pillar3_augmentation.py` — trigger matrix, shared-budget cap, provenance stamping, additive combine, graceful degradation, section render, and pipeline integration (25 pass / 1 skip; the skip is the select()-absent path, expected). Full non-live suite green at this head; ruff check + format clean; OPSEC sweep clean on the new files. Bumps `__version__` 2.0.63 → 2.0.65 (merge-time version bump for the pillar-3 PR head; dual-digit patch per X.Y.ZZ convention; version-sync gate across src / README / setup / pyproject passes).

### v2.0.64 (2026-09-28)
- **Task-aware recall selection (Issue #223, PR #232):** closes the "recall returns recent-N raw captures, not what the current task needs" gap. A new task-aware `select()` in `auto_recall_engine.py` plus a `SelectionResult` dataclass replace the blind recent-N slice: the candidate pool is scored on a five-dimensional weighted basis — query-match, recency, and the recall sub-signal set (gap / diff / action / done / context) — against the single named recall-loop config root introduced in v2.0.63 (`k`, `B_tokens`, `RESERVED_SLOTS`, `SUPERSESSION_ATTENUATION`, `recency_tau_days`), with an explicit reserved augmentation slot reserved so the downstream pillars (temporal validity, cross-domain tunnels) can overlay their scoring without re-deriving the base. Scoring is deterministic — a canonical `(-final, -base, key)` sort with no random / time / HTTP anywhere in the selection path — so identical inputs yield a byte-identical selection. New test suite `tests/test_task_aware_selection.py` (18 tests) covers the base-weights-sum invariant, the five-dimension contracts, reserved-slot reservation, determinism across repeated calls, and the kept/dropped budget split; the suite fails collection at the pre-fix head (the `SelectionResult` import is absent at that SHA) and passes in full at this head. Merged with a regular (non-squash) merge commit to preserve the per-commit traceability trail; OPSEC-clean in the diff; full suite green.

### v2.0.63 (2026-09-27)
- **Install-doctor restart-coupling bridge (Issue #222):** a new check, `check_version_alignment`, closes the blind spot where every other doctor check reads only the *installed-package* state — so a long-lived host process (the daemon that injects the recall block, a running `memchorus-recall` worker, an old `pytest` session) that has not restarted after a `pip install --force-reinstall git+…@SHA` install still shows a fully-green report even though the host is executing the old in-memory copy of `memchorus`. The new check compares the in-process `memchorus.__version__` against the installed (pip-metadata) version: mismatch → `FAIL` with an explicit "restart the host process" message; installed version not determinable (standalone dev tree / no pip record) → `WARN` naming that fact explicitly rather than silently passing; identical → `PASS`. Registered as the 10th check in `run_checks()`; new test suite `tests/test_install_doctor_version_alignment.py` covers all four branches (PASS / FAIL-mismatch / WARN-no-installed / WARN-no-in-process) plus its presence in the runner. Bumps `__version__` 2.0.62 → 2.0.63; version-sync gate (src + README) passes; full suite green.

### v2.0.62 (2026-09-27)
- **Read-boundary unwrap for the routing envelope (fixes #226 REVIEW finding, card t_465781fc):** the v2.0.61 `save()` change wrapped *every* non-dict body in the annotated `{"_content": …, routing_kind, emission_kind, …}` envelope and appended the routing keys to every dict, which broke three pre-existing legacy round-trip invariants — `test_project_record_schema` and `test_profile_isolation` assert `orchestrator.retrieve(key) == <original value>`, and `test_recall_locationstandard`'s scratch-distractor path-scan reads the note text via `source.search()`. Root cause: no symmetric read path existed, so the envelope leaked to callers that predate the routing contract. Fix, in `orchestrator.py`: new `_unwrap_routing_payload()` staticmethod applied at both orchestrator read choke points (`retrieve()` and `retrieve_with_source()`) — it strips the routing annotation keys and unwraps a `_content` envelope back to the original body, restoring byte-identity for legacy readers. The *raw source* read is untouched, so new routing readers (the #226 test battery) still see `routing_kind` on the stored payload. `_search_source_text()` also recovers the `{"_content": …}` body during search-based path scanning. Two #226-authored assertions (`test_gap_features.py::test_explicit_save_works`, `test_gap023…::test_delete_after_save_retrieves_none`) were aligned to the corrected contract: body equality through the orchestrator façade, annotation assertion through the raw source. New regression test `test_save_wiring_backwards_compatible_round_trip` locks in both views. Full non-live suite: **2192 passed, 0 failed** (the pre-existing `test_natural_live_e2e` live-MCP teardown hang — also present at clean master `51574cf` — is unrelated). Bumps `__version__` 2.0.61 → 2.0.62 (bug-fix; dual-digit patch per convention; OPSEC clean).

### v2.0.61 (2026-09-26)
- **Write-time surface-routing classifier (Issue #226):** new `memchorus.surface_routing` module — a pure `route(content, context) -> Surface` classifier implementing the spec's decision rules (R0 conservative drawer sink, R1 standing preference → MEMORY, R2 rule-of-state shape/temporal → KG, R3 contextual verbatim → DRAWER, R4 first-match-wins) with the full AC-1…AC-8 acceptance matrix. The orchestrator's `save()` now derives a surface for every write and attaches the decision to the persisted payload — `routing_kind`, `emission_kind` and the `rule`/`reason` — so whatever backend stores a fact also stores *why* it is where it is (the §7.3 value-carrying contract, matching the existing `_enrich_value_with_metadata`/`_attach_payload_locator` envelope convention). A machine-parseable single-line structured decision log fires on each save so observability can audit routing without re-running the classifier. Routing is additive and never fails a save (failures degrade gracefully to the drawer with the original body preserved). Two legacy byte-identity round-trip assertions — `test_gap_features.py` and `test_gap023_orchestrator_facade_methods.py` — were updated to expect the routed envelope (body intact + `routing_kind` present) rather than a bare original body; the rest of the write-path suite is unchanged. New test: `tests/test_surface_routing.py` (45 tests, AC battery + pure-classifier unit tests, all pass without live MCP via the recording-fake-source pattern); OPSEC clean (no agent names, tokens, or connection strings in the diff — fixtures use `acme-org/project` / `AgentA`). Bumps `__version__` 2.0.60 → 2.0.61 (feature / new payload-contract field, dual-digit patch per convention; version-sync and OPSEC gates both pass).

### v2.0.60 (2026-09-26)
- **MemPalace pointer-integrity hardening (Issues #219, #220, #221):** three fixes close the "stored/returned pointer is a garbled Python-repr or a hard miss that dangles the caller" hole, each in its own contract boundary so a future regression surfaces at the right seam. (#219) The low-signal gate `_should_collapse_low_signal` in `hooks.py` gains an `ast.literal_eval` fallback after `json.loads` fails, so a *bare single-quote Python-repr dump* (e.g. a dumped `{'key': …}` dict-repr or `{'a': 1}`) is recognised as a structured blob and collapsed to a `read it: retrieve(key=…)` gist line — rather than leaking raw as body content — closing the last shape the #217 gate did not catch. (#220) The auto-capture *write* path in `hooks.py` now routes structured tool output through a new deterministic `_emit_body` serializer (canonical JSON for dict/list/tuple/set and objects with a real `__dict__` bag; a tagged `str-repr-like` kind otherwise) and attaches `emission_kind` to the save payload, so a `str(dict)` / `str(<lib object>)` no longer round-trips as an opaque single-quote repr that downstream recall cannot classify. (#221) `mempalace_memory_source.retrieve` implements a three-outcome read contract: a warm cache hit returns the body, an absent key returns the new module-level `RETRIEVE_MISS` sentinel (distinguishable from a present-but-empty body), and an optional `_refetch_live(key)` hook lets a subclass backfill a live value before falling through to the sentinel; the orchestrator folds the sentinel back to `None` at its three three-outcome call sites. New tests: `tests/test_mempalace_robustness_fixes.py::TestPythonReprGate` (#219, single-quote dump now collapses), `tests/test_write_side_tagging.py` (#220, `_emit_body` determinism + `emission_kind` tagging), and `tests/test_retrieve_pointer_contract.py` (#221, three-outcome contract + `_refetch_live`). Two legacy assertions that asserted a bare `None` from `retrieve()` on a cold key — `test_gap_features.py` and `test_mempalace_mcp_integration.py` — were updated to accept sentinel-or-`None` as "not found". Full suite green (2160 passed), target tests RED at clean HEAD; OPSEC clean. Bumps `__version__` 2.0.59 → 2.0.60 (bug-fix / contract hardening; dual-digit patch per convention; version-sync and OPSEC gates both pass).
### v2.0.59 (2026-09-21)


- **Working-state write path — the active project's session state now lands in the corpus (Issue #209, a1):** #206/#209 shipped the *read* side of project-scoped memory (the `(a2)` `closet_bound_result` rank predicate and the `(b)` corpus-balance diagnostic), but the corpus they ranked and counted was effectively empty of per-project state — `mempalace_status` showed ~156 drawers all in one learning wing and `closet_boost` read `0.0000` on every result because there was nothing project-bound to boost. This release lands the missing `(a1)` *write* half. New `memchorus.working_state_seeder` module (`WorkingStateSeeder` + `compose_snapshot`, `resolve_slug`, `state_hash`, and an in-process `SESSION_SEED_CACHE` idempotency gate) composes a bounded, deterministic working-state snapshot (goal / in-flight / open kanban / blockers / next-3 actions) and routes it through the MemPalace source to exactly one drawer per active project, always upserted (a changed state-hash produces a new `PROJECT_<slug>_<hash>` cache key, so one drawer per project is preserved). `hooks.on_session_start` calls `_seed_working_state(seed=True)` (idempotent, before the orientation search runs) and `hooks.on_session_end` calls it with `seed=False` (upsert, persisting the final state) so the `(a2)` ranking surface has fresh project state at both ends of a session. The MemPalace source admits the `WORKING_STATE` category into its wing/room maps, resolves the active project once via the shared `orientation._resolve_project` resolver, stamps `project=<slug>` on the drawer at write time (A3 project-stamp), and `search()` re-emits `project` + `wing` on each result item (Q1/Q2 emission, AC-W5) so the `(a2)` binding predicate's primary signal (`result["project"] == active_project`) fires for freshly-written drawers — the exact "`closet_boost` never fires" complaint of #209 is structurally closed. `orientation._resolve_project` gains a CWD-exists + home-dir heuristic (A2 guard) and rejects raw-hex kanban task IDs (AC-W2). **AC-W5 load-bearing bridge, proven with real terminal output:** a real `WorkingStateSeeder` writes a working-state drawer to a real in-process `MempalaceMemorySource`; that source's `search()` returns a hit carrying both `project` and `wing`; the already-merged `(a2)` `closet_bound_result` classifies it **bound=True**; and under a real `RelevanceScorer.score_and_rank` the bound drawer earns `closet_boost=0.3500` while the unbound one stays at `0.0000`. No double-scope (AC-W9): touches neither `relevance_engine.py` nor `corpus_balancer.py`; all changes are confined to the seeder + hooks + wing/room routing + resolver guard + 3 test files. New tests: `tests/test_working_state_seeder.py` (AC-W1..W4, W7), `tests/test_hooks_session_start_seeds.py` (AC-W3 idempotency / wiring / never-raises), `tests/test_active_project_detection.py` (AC-W2 resolver, AC-W5 search+rank bridge, AC-W6 non-regression). OPSEC clean (`opsec_sweep.py --verbose` exit 0; no operator paths, agent names, or mail domains in the diff or commit). Bumps `__version__` 2.0.58 → 2.0.59 (new feature; dual-digit patch per convention; 4-source sync verified via `scripts/check_version_sync.py`).

### v2.0.58 (2026-09-18)

- **Within-Tier-0 sub-signal re-sort (Issue #206, R4–R6 seams):** the #206 v2
  shipped the *partition* — bound drawers first, unbound after — but every
  drawer inside the bound tier was still ranked purely by content similarity.
  A `DONE` drawer (weight 0.10) could outrank an open `GAP` drawer (weight
  0.40) in the active project if its text happened to overlap the query more.
  This release adds a secondary sort key *within* the bound tier: each
  `RankedResult` in Tier 0 now carries `meta["signal_type"]` (the category
  label — the primary path; content-keyword scan is the fallback),
  `meta["sub_signal_score"]` (the additive weight: `gap=0.40`, `diff=0.30`,
  `action=0.30`, `done=0.10`, `context=0.05`), and
  `meta["effective_score"]` = `min(score + sub_signal_score, score_max=1.0)`
  stored alongside the uncapped `meta["_effective_raw"]`. The Tier-0 sort key
  is now `(_effective_raw, effective_score, score, authored_at)` all
  descending — so when two drawers compute to the same raw score (e.g. a
  `GAP` drawer at 0.70 and a `DIFF` drawer at 0.70, both content-equal to the
  query), the sub-signal weight is what breaks the tie on the uncapped
  `_effective_raw` (gap → 1.10, diff → 1.00), and the stored `effective_score`
  cap of 1.0 for both never hides the ordering. The `ContextWeight` and
  `RelevanceScorer` public API surface is unchanged from v2.0.57 in all
  respects except the new Tier-0-only meta fields; unbound (Tier-1) and
  no-active-project runs are byte-identical to pre-#206 (AC-5 / EC-1). New tests in
  `tests/test_active_project_ranking.py`: AC-1 bound-first partition,
  AC-2 gap-leads + sub-signal partition, AC-5 no-project degradation,
  AC-8 result-shape contract, effective-score ceiling, per-category
  classification (metadata path + content-keyword fallback + additive
  multi-signal + context-fallback), zero-bound counter, multi-profile
  request-scope, and searcher-layer non-interference. OPSEC clean.
  Bumps `__version__` 2.0.57 → 2.0.58.

### v2.0.57 (2026-09-17)

- **Hot-path recall injection now carries usable content (Issue #207):** before this release every long injected recall entry was a *reference* — a locator line plus `read it: retrieve(key=...)` — with zero body text, which forced the exact "remember to go read it" mode the system exists to eliminate. Now each entry decides its own form against a per-entry inline threshold: bodies at or under the threshold are injected **inline in full**; longer ones keep the locator line and `retrieve(key=…)` handle but additionally inject a **capped preview** of the body's opening lines (`PREVIEW_MAX_CHARS = 240`, capped locator line stays at 150 chars per the #140 criterion) so the agent can act on the shape of the content immediately, with the full body one tool call away on demand. New config knob, resolved in three layers with first-match-wins (`hooks._resolve_inline_threshold`): (1) `MEMCHORUS_RECALL_INLINE_THRESHOLD` env var (integer 0..50000; `0` forces locator+preview on every entry; empty string falls through); (2) per-profile `config.yaml` `memchorus.recall.inline_threshold` (same semantics; `~`/`null`/`''` is an explicit opt-out that restores the pre-#207 keys-only behaviour by returning `None`); (3) default **300**. Call-site mapping (`should_inject_locator` in `src/memchorus/locator.py`, threshold param) keeps all pre-#207 call sites working unchanged when the knob is left unset. `memchorus-doctor --status` gains the "N of M entries injected inline, K as key+preview" one-line diagnostic (Issue #207 deliverable 4) rendered from the per-render call-site tags the recall renderer already emits (`mode ∈ {inline, locator_preview, suppressed, dropped-marker}`). 18 new tests in `tests/test_207_hot_injection.py` + 3 in `tests/test_207_human_split.py`: threshold resolution order (env > config > default), the `None`/`0`/positive boundary branches end-to-end, inline-in-full vs locator+preview form selection over real fixture bodies, preview cap enforcement, and the doctor line's counts under a mixed render. OPSEC clean (`opsec_sweep.py --verbose` exit 0). Bumps `__version__` 2.0.56 → 2.0.57 (dual-digit patch per convention; 4-source sync verified via `scripts/check_version_sync.py`).

### v2.0.56 (2026-09-17)

- **Project-scoped recall: the active project's drawers partition to the top of every ranked result set + corpus-imbalance diagnostic (Issues #206 + #209):** before this release a search hit from the *active* project was scored the same as any other hit — a lower-similarity note from project A could outrank a stronger one from project B purely because its text-overlap happened to be marginally better in a cross-project pool, and there was no way to tell whether the cloak was doing anything at all. `ContextWeight` gains two defaulted fields (`active_project: Optional[str] = None`, `closet_boost_factor: float = 0.35`) so every pre-existing `ContextWeight()` construction is backwards-compatible. `RelevanceScorer.score_breakdown` computes `closet_boost = factor` when the result is *bound* to the active project and `0.0` otherwise ("bound" = the drawer's `key` matches `project:<slug>` *or* begins with `<slug>/`, or its `wing == active_project` — covers every shape the live MemPalace path emits). That value is surfaced on every `RankedResult.meta["closet_boost"]` and inside `meta["score_breakdown"]["closet_boost"]`, so a reading-side consumer (doctor, agent) can branch on it. `score_and_rank` partitions the pool: bound (active project) first, then unbound, each bucket stable-sorted by score descending — a lower-similarity hit bound to the active project now beats a higher-similarity unbound hit, which is the entire point. `MemoryOrchestrator` resolves the active project once per `search()` call via the same `orientation._resolve_project` resolver the E2 (`#208`) write path uses, and injects it into the caller's `ContextWeight` when the caller hasn't set one explicitly — so the cloak applies automatically in every agent session, but an explicit caller-supplied `active_project` is always honoured verbatim (a caller that wants to opt out passes `active_project=None`). A small process-global counter (`closet_stats()`, thread-safe, `reset_closet_counters()` for tests) tallies `queries_seen / queries_with_active_project / bound_results_surfaced` so the diagnostic can answer "how often was the cloak actually doing anything?" The `MemPalaceMemorySource.status_report()` method composes the resolver's active project, the closet counters, and a local-cache wing/drawer census (top-3 by drawer count + total) without raising — returns a `partial` report with a `reason` when there is no cache or no orchestrator, so the flag degrades gracefully outside an active agent session instead of erroring. `memchorus-doctor` gains a `--status` flag (human + `--json`) that renders exactly that report: the active project, the closet counters, the top wings, and the top-wings' share of the corpus (the "imbalance" number issue #209 asks for) in one line. 20 new tests in `tests/test_project_scoped_recall.py` cover: the cloak value on a bound result equals the configured factor (default 0.35, and a non-default 0.20), the value on an unbound result is 0.0, all-zero when no active project is set (AC4), all seven predicate branches (bound by wing / by `project:` key / by `<slug>/` compound key / unbound different project / case-insensitive / `None` / empty string / non-dict), partition ordering (a lower-similarity bound hit beats a higher-similarity unbound hit; within the bound partition ordering is still by score), and the counter accumulation across multiple `score_and_rank` calls. The `--status` command is exercised directly via a fresh temp-dir cache: `status_report()` returns the documented shape, `active_project` is passed through verbatim, `top_wings` reflects what was planted, and `total_drawers` totals correctly while degrading to `partial` with an explanatory `reason` when the cache is empty. `ContextWeight` gains only the two new defaulted fields — every existing constructor call and keyword-argument site compiles unchanged (verified: `tests/test_checkpoint_session_end.py` and `tests/test_project_scoped_recall.py` both green together, 33/33, on top of the full-repo pass of 293 prior tests with only 2 pre-existing failures already present on clean `origin/master` — `test_installed_version_matches_source_when_installed` and `test_files_materialize_at_custom_path`, both environmental, both unrelated to the code paths in this release). OPSEC clean (`opsec_sweep.py --verbose` exit 0; test fixtures use `/tmp` temp dirs, no operator paths, no agent names, no project codenames). Bumps `__version__` 2.0.55 → 2.0.56 (new feature + diagnostic; dual-digit patch per convention; 4-source sync verified).

### v2.0.55 (2026-09-15)

- **Session-end auto-checkpoint: the active project lands a fresh `project:<name>` record in SSoT on every `on_session_end` (RELEASE #208 / Issue #208):** the #163 "project:<name> → skill+doc_path" chain shipped the *read* side — `orchestrator.resolve_project_record(key)` + `on_session_start` rendering — but the *write* side was manual: a human filing a drawer, a skill PR, or (in the worst case) nothing, so the next session resumed against a stale, rule-derived location and a default pointer that said nothing about the work just completed. This release fills write-side only; the read-side is unchanged and the existing IMPL #163 invariants (verified-location, self-sufficient pointer, zero auto-filing of the "active project" concept, graceful no-op outside a repo) all survive. New `memchorus/checkpoint.py` (230 LoC) exposes `build_checkpoint_record(project_name, cwd, user_texts)` → `(key, value)`: the *location* carries the *verified* working root (the CWD we actually operated in, not a rule-derived inference), `source=ssot:session-checkpoint#<slug>`, `verified_at=<now UTC>`; the *standard* is the repo §2.4 default pointer (always-pass `memchorus-memory/../../docs/design/2026-07-23-active-project-context-standard.md`), plus a *session gist* (latest user message, ≤ 120 chars, ellipsised) and up to 6 frequency-ranked topic terms (stopword-filtered, deterministic). `write_checkpoint(orchestrator, project_name, cwd, user_texts)` wraps `build_checkpoint_record` + `orchestrator.save(key, value, category="SESSION", metadata={"provenance": "memchorus.session-checkpoint", "kind": "checkpoint"})`; degrades to `None` on missing orchestrator, empty name, non-callable save, or rejected save — never raises into the teardown path. `hooks.on_session_end` gains one guarded block before auto-tuning that calls `_resolve_project(getcwd())`, passes the session's user-text turns, and surfaces the saved key in the `on_session_end` return envelope as `{"checkpoint": "project:<slug>"}` when present. 13 focused tests in `tests/test_checkpoint_session_end.py`: built-record validates against the §2.3 contract (full `validate_project_record`), empty-session validity, value shape, save() invocation (key/value/category/metadata), five degradation paths (orchestrator None / name empty / no save / save→False / name-only), gist cap + latest-message precedence, topic frequency/stopword filtering, and the `on_session_end` integration (runs + returns key; does not interrupt teardown on failure). Full-repo regression: 455 passed / 1 skipped / 1 existing-env error, no hook/recall regressions. OPSEC clean (repo-identity author trailer). Bumps `__version__` 2.0.53 → 2.0.55 (new feature; dual-digit patch per convention).

### v2.0.53 (2026-09-14)

- **Natural-e2e harness now genuinely enables MemChorus; steps 3/4 gated on the real memory/recall path (RELEASE #205 / Issue #200):** the natural-e2e harness (introduced in #197) let a child agent with the memory path **genuinely disabled** (model-only config + `--ignore-rules` → `skip_memory=True`, so the `memchorus.hooks` plugin never loaded and recall never fired) pass the step-3 "memory saved" and step-4 "recall" acceptance gates on *prose word-presence alone* — the model writing the words "memory" / "recall" was enough to pass. This release fixes the fixture and the gate, in a single test file (`tests/test_natural_live_e2e.py`, +613/-35): **`_enabled_config_yaml` / `_disabled_config_yaml`** mirror the production config shape for the positive fixture (`plugins.enabled: [memchorus]` + `mcp_servers.mempalace` + `memory.provider`) and stay model-only for the negative control; **`_assert_enabled_config` / `_assert_disabled_config`** are setup-time guards that fail fast if the on-disk YAML lacks the expected shape (kills the silent no-load regression class); **`_memory_tool_succeeded`** reads the structured `memory_tool` result envelope (`write saved` / `"success": true`) rather than prose keywords; **`_recall_block_contains_seeded`** asserts a NON-EMPTY `[MemChorus Memory Recall]` block carrying the seeded prior-analysis key (`prior-coverage-baseline-adaptive-threshold`) or a distinctive fragment — a real recall hit, not a bare `session_search` presence grep. `--ignore-rules` is dropped from the positive `live_agent_run` launch and **retained** in the `neg_agent_run` negative control. A deterministic **`TestNegativeControlPredicates`** battery (no live agent — milliseconds) pins the predicate boundary: a prose-only transcript (names "memory" / "add_drawer" / "recall" / "prior analysis" in prose but has no structured success signal and no recall block with the seeded key) fails both predicates, with the memory path OFF as the discriminator between structured and prose. The live **`TestPositiveVsNegativeControl`** pair carries the real E2E signal. OPSEC clean (repo-identity author trailer only; `scripts/opsec_sweep.py` hard-tier PASS on 240 files — no operator paths, agent names, or mail domains in added lines). Bumps `__version__` 2.0.52 → 2.0.53 (test-only change; dual-digit patch).

### v2.0.52 (2026-09-10)

- **Pre-push board-card gate: PR-referencing commits must be wired to a real, owned Kanban card (RELEASE #203 / Issue #203):** the recurring failure mode — a PR landing on `master` with its board card still unowned/unclaimed (IMPL #201 was the concrete instance) — is now a *mechanical* gate rather than another prose rule. New canonical module `memchorus/pre_push_gate.py` enforces the commit convention **every `(#N)` PR-referencing commit must carry a `Board-Card: t_<hex>` trailer pointing at an existing, owned, non-archived card**, and a new `.githooks/pre-push` POSIX dispatcher + `scripts/install-hooks.sh` idempotent installer (sets `core.hooksPath=.githooks`) wire it into local push. The read path resolves `$MEMCHORUS_KANBAN_DB` then `~/.hermes/kanban.db` / `~/.config/hermes/kanban.db` and is a read-only `SELECT status, assignee`; pure decision logic (`extract_pr_ref`, `extract_board_card`, `check_commit`, `evaluate`) is fully unit-testable. `tests/test_pre_push_gate.py` (20 tests) exercises the real code path against a fixture board: PR-ref+valid-trailer PASS, trailer→missing-card FAIL, PR-ref-no-trailer FAIL, plain-commit PASS, plus archived/unowned rejection, last-trailer-wins, in-body trailer, no-local-board note, env override. CI hosts don't ship the operator's board, so this is a **local pre-push gate, not a CI step** (non-goal enforced). Skill `development-process` `references/execution-discipline.md` names the gate + convention. OPSEC clean (repo-identity author trailer; no operator paths / agent names / mail domains). Bumps `__version__` 2.0.51 → 2.0.52 (new feature).

### v2.0.51 (2026-09-10)

- **`tests/test_natural_live_e2e.py::test_final_synthesis_labelled` regex false-fail fixed (RELEASE #201 / Issue #201):** #200's VERIFY run found that the final acceptance step — "end the transcript with a *labelled* synthesis section" — failed on a genuinely-labelled 27B transcript. The old detector `^(#{1,6}\s+.+|synthesis|summary synthesis|summary|findings)` anchored *every* alternative to column 0 under `re.MULTILINE`, so the label shapes the 27B model actually emits — `Worth remembering (synthesis)` and `coverage investigation — findings` — were both silently dropped. This release replaces the detector with a module-level `_synthesis_section_found()` (constants `SYNTHESIS_KEYWORDS` + `SYNTHESIS_MIN_CHARS_AFTER`) that checks for any synthesis keyword (`synthesis`, `summary synthesis`, `summary`, `findings`, `worth remembering`) appearing anywhere in the transcript with at least 400 non-whitespace characters of substantive content following it — a section, not a passing word. A new deterministic unit-test battery `TestSynthesisSectionFound` (8 cases) pins the detector's accept / reject behaviour: the two real mid-line labels PASS, `"synthesised"` (not a `synthesis` label) REJECTS, a body where a keyword is named but nothing follows REJECTS, and the markdown-header canonical form still PASSES. The live assertion `test_final_synthesis_labelled` now delegates to the same detector, so the gate's semantics are tested in milliseconds and in minutes against the real agent. Bumps `__version__` 2.0.50 → 2.0.51 (next free patch).

### v2.0.50 (2026-09-08)

- **MCP `read_timeout` float fix + surfacing `BaseExceptionGroup` root cause (RELEASE #196 / Issue #196):** two long-standing silent-failure traps in the live MemPalace MCP path. **D1 — float `read_timeout`:** `mcp==2.1.x` rejects a `datetime.timedelta` `read_timeout` (its own stub annotates `timedelta`, but the dispatcher does `float + timedelta` and raises `TypeError`). All three `ClientSession` call sites in `mempalace_memory_source.py` now pass `float(seconds)`, and the now-unused `timedelta` import is dropped from both `mempalace_memory_source.py` and `mempalace_persistent_session.py`. **D2 — surface `BaseExceptionGroup`:** the four swallow sites logged only the bare `type(e).__name__` (`"ExceptionGroup"`), which is exactly why the real `TypeError` hid for months. A new shared helper `summarize_exception_group()` (placed in `mempalace_persistent_session.py`, the leaf module, to avoid a new circular-import edge in the #191/#193 hot-spot pair) peels single-exception wrapper groups, extracts the first true root cause, reports its type + message, and attaches the deepest traceback frame (`file:line in func`); it is wired into all four sites. **D3 — test gate:** `tests/test_synthetic_natural_e2e.py` now asserts the live-MCP invariants (pytest-enforced) and `main()` asserts `fcount == 0`, so a pytest-collected run can no longer pass vacuously; live tests still `pytest.skip` under `PYTEST_CURRENT_TEST` (kill-switch) and run for real in script mode. Verified in an isolated non-`__editable__` venv (`mcp==2.1.1`, no `__editable__` finder, no egg-links, `memchorus 2.0.50`): script-mode E2E **10/10 passed** (the live reconnect path was exercised, with D2 surfacing `MCPError: … (origin: jsonrpc_dispatcher.py:444 in send_raw_request)` rather than a bare `ExceptionGroup`). Full suite **1917 passed / 10 skipped**, 0 failed, exit 0. Targeted MCP/exception-group suites **36/36** green. OPSEC clean (standard repo author identity only; no operator paths / agent names / mail domains in the diff body or commit message). Bumps `__version__` 2.0.49 → 2.0.50 (next free patch; master already held 2.0.49 via the #191 test gate).

### v2.0.49 (2026-09-08)

- **Test gate for the #191 circular-import fix: the missing genuine RED→GREEN gate landed (RELEASE #191 follow-up / PR #195, merge `92396cd`):** the #191 fix (PR #193) was real and merged, but the named regression test `tests/test_bootstrap_alias_routing.py` is **not** a discriminator for it — it asserts `MEMCHORUS_CONFIG` key-alias routing, which stays green on the pre-fix head too, so a future regression of the circular import would have passed CI silently. This release adds the missing genuine gate, `tests/test_issue_191_mempalace_bootstrap_constructs.py` (4 tests, each spawning an isolated fresh-subprocess child with `MEMCHORUS_AUTO_ENABLED=true` + `HERMES_HOME=<tmpdir>` so the bootstrap path runs from a cold interpreter — the only condition under which the #191 circular import manifests). Test 4 is the discriminator: it inspects the child's own stderr for the exact `partially initialized module … circular import` signature and asserts the count is 0 — the #191 symptom itself, which the `__getattr__` fallback recovers *after*, making the final stdout state identical to GREEN on both heads. RED (pre-fix head `d5f919f` / 2.0.46): 1 failed / 3 passed, `CIRCULAR_LOG_LINES=3` with the exact signature. GREEN (post-fix head `92e90d7`): all 4 pass, `CIRCULAR_LOG_LINES=0`. Full suite **1917 passed / 10 skipped** in isolated non-editable installs. All 6 CI gates green on the merge head; OPSEC clean (no `/home/` paths, agent names, or mail domains in the diff or commit message). No runtime, API, or packaging behaviour changed — test-only addition. Bumps `__version__` 2.0.48 → 2.0.49.

### v2.0.48 (2026-09-07)

- **Docs test exclusion: `.pending-issues/` scratch dir no longer trips the phantom-palace-layout lock (RELEASE #192 / Issue #192):** `test_docs_phantom_palace_layout` scans human-facing markdown for stale references to a previously-removed palace layout and asserts they're gone. Issue-draft scratch notes under `.pending-issues/` legitimately quote the old layout while still being worked on, so they must be excludable from that lock without weakening it. The fix adds `.pending-issues` to the test's `_EXCLUDE_DIRS` path-component set **and** to `.gitignore`, leaving every real doc (README, docs/, tests/) still scanned. Exclusion is narrow and the `".pending-issues"` entry matches the test's own `part in _EXCLUDE_DIRS` logic exactly (empirically confirmed). RED→GREEN reproduced independently in isolated non-editable installs: pre-fix head `d5f919f` fails the scratch note, post-fix head `42e7825` passes with the guard still alive. Independent review **APPROVE** — OPSEC clean, two files, zero new ruff findings. Bumps `__version__` 2.0.47 → 2.0.48.

### v2.0.47 (2026-09-07)

- **Bootstrap circular-import fix: bind `palace_path` as a real submodule (RELEASE #191 / Issue #191):** v2.0.46 silently regressed the `MEMCHORUS_CONFIG` `memory_dir` override — during `_bootstrap()`, `mempalace_memory_source` read `palace_path` as a package attribute while the package was only partly initialised, which re-entered the package `__getattr__('palace_path')` → `_trigger_lazy_bootstrap()` → `_bootstrap()` and re-imported the same module mid-import, raising `ImportError`. Bootstrap then fell back to a bare `MemoryOrchestrator`, dropping the configured `memory_dir`. The one-line fix binds the module directly with `import memchorus.palace_path as palace_path`, which loads the submodule straight into `sys.modules` and bypasses the package `__getattr__`. Single-file, +1/−1 on the import line. RED→GREEN reproduced independently in isolated non-editable installs: pre-fix head `d5f919f` shows the `#191` circular-import `ImportError` + inactive orchestrator; post-fix head `26c26b1` is clean with the orchestrator active. Independent review **APPROVE** — OPSEC clean, single commit, zero new ruff findings. Bumps `__version__` 2.0.46 → 2.0.47.

### v2.0.46 (2026-09-06)

- **Read-source markers + degradation surfacing + recovery probe (RELEASE #184 / Issue #184):** MemChorus recall used to return results without stating *where* they came from, and a dead MemPalace connection silently degraded to local fallback with no visible signal. This release makes the read path self-describing and the fallback loud. **`mempalace_memory_source.py`:** new explicit source markers — `SOURCE_MCP_LIVE = "mcp-live"` (result came from a live MCP-backed MemPalace read) vs `SOURCE_LOCAL_FALLBACK = "local-fallback"` (MCP unreachable, served from local Hermes default files) — and `recall_kg()` now keeps **`None` (source unreachable)** distinct from **`[]` (present but empty)**, live-only, so a disconnected KG is never misread as an empty one. **`hooks.py`:** degraded-source detection on the live path renders a short provenance note into recall output; the character ceiling now accounts for the note so the visible result set never overflows its budget. **`relevance_engine.py`:** recovery probe wired into the serve path (`search()` → `_ensure_connected()`) reuses the existing reconnect helper — no new connection machinery — and `_canonical_source_for_scoring` maps `mcp-live` → `mempalace` for score-table lookups only (display keeps the precise marker). **`install_doctor.py`:** `memchorus-doctor --recall` surfaces the active read source and any degradation. 13 new tests in `tests/test_issue_184_read_source_markers.py` (marker contract, `None`-vs-`[]` distinction, degraded-note rendering, ceiling arithmetic, probe wiring). Independent review **PASS** — all 6 acceptance criteria verified with machine evidence, OPSEC clean, zero new ruff findings. Full suite **1916 passed / 6 skipped** post-merge. Bumps `__version__` 2.0.45 → 2.0.46.

### v2.0.45 (2026-09-06)

- **Pre-commit OPSEC sweep gate (t_b5aa0970 / #188):** a two-layer working-tree leak gate that stops operator PII (`/home/<user>/`, `@gmail`/`bubo@`/`@bubo`) from ever reaching a GitHub PR. **`scripts/opsec_sweep.py`** — stdlib-only, cross-platform (Linux + Windows), no venv required — scans tracked *and* untracked text files in the working tree in one pass. Two-tier severity: *hard* (operator-PII strings; non-zero exit on any hit, fails CI) vs *warn* (project-convention tokens like `~/.hermes` and profile-name fixtures; reported but not failing; promote with `--strict`). A minimal, file+reason-annotated allowlist suppresses the 5 known legitimate hits (test fixtures proving OPSEC, doc placeholders, the gate script's own self-referential docstrings) without blanket-excluding entire files. `--json` emits a machine-readable report for automation. **`.github/workflows/ci.yml`** — new `opsec-sweep` job (ubuntu-latest, py3.11, stdlib-only): runs `python scripts/opsec_sweep.py --verbose` on every PR/push to master, plus `--list-allow` for the audit trail. The job fails the entire run on any hard leak, making the 17-incident that was missed by tracked-only `git grep` (PR #188) impossible to repeat. Bumps `__version__` 2.0.44 → 2.0.45.

### v2.0.44 (2026-09-06)

- **Cross-case project-record resolution test (IMPL #163.5 / spec §3.1, §5.2 assertion 6):** closes the one non-blocking gap left by REVIEW #163.3 — §5.2 assertion 6 (case normalization: `project:MemChorus` vs `project:memchorus`) was previously proven only *indirectly* by the sibling `retrieve()`-level tests in `tests/test_project_record_schema.py` and a manual live probe, with no test inside `tests/test_recall_locationstandard.py` pinning the resolver's cross-case behaviour. Adds one test, `test_resolve_project_record_across_case_boundaries()`, following the existing `orch_setup` fixture style: saves a record under an ALL-CAPS key (`orch.save("project:MEMCHORUS", rec)`), then resolves with a lowercase query (`orch.resolve_project_record("memchorus")`) and asserts the **stored** record came back — exact `canonical_root` (`/workspace/Code/MemChorus/`, which a rule-derived fallback would never match, as it slug-lowercases the stem), `source == "ssot:ORGANIZATION.md#memchorus"` (the `ssot:` prefix is the discriminator that separates the non-derived stored record from the `derived:` fallback a lookup miss would yield), the stored `verified_at`, and the stored `standard.skill` / `standard.doc_path`. Test-only; no runtime, packaging, or API surface changed. Local suite `tests/test_recall_locationstandard.py` + `tests/test_project_record_schema.py`: 63 passed / 0 failed. Bumps `__version__` 2.0.43 → 2.0.44 (next free patch slot).

### v2.0.43 (2026-09-06)

- **Keyed project-record recall dispatch (IMPL #163.2 / spec §3.3, §4, §6.4):** turns the v2.0.39 schema into a **keyed, deterministic** recall channel that is *distinct from* (and never participates in) the ranked semantic path — so a scratch note can never out-rank the canonical root (the spec's §3–4 crux). **`orchestrator.resolve_project_record(name)`** (§3.3 return contract) resolves each channel **independently**: `location` (exact-key `project:<slug>` record → §6 SSoT row → §2.4 derived default, each carrying `verified_at` from the SSoT row or `null`) and `standard` (the record's own pointer → §2.4 versioned default), and returns `{"location":…,"standard":…,"reconciled":[…]}`. **`reconcile_project_locations()`** (§3.3) emits **only** `{"role":"scratch","path":…/,"relation":"duplicate/fork, not the working copy"}` — the canonical root itself and any internal sub-path are excluded under `~`-expand / trailing-slash / case normalisation, and nothing here ever becomes `location.canonical_root`. **`_ssot_read_cached()`** (§6) reads the canonical `Bubo_Wisdom/Projects/ORGANIZATION.md` **once per session** under a lock and never re-reads it inside a turn/loop (`Bubo_Wisdom` is never a memory source); **`clear_project_record_cache()`** (added by this commit — it was referenced in the docstring but never defined in the earlier drafts) resets that cache per spec §6.4 so a session restart re-reads fresh. **`behavioral_trigger.py`:** new `DecisionPoint.PROJECT_START` (priority 5 — low, a keyed lookup, never auto-recalled by `priority()`); `DetectedPoint` gains an optional, defaulted `project_name` so every existing constructor/call site keeps working. **`auto_recall_engine.py`:** `_QUERY_MAP[PROJECT_START] = None` sentinel (§4.1) — routed to `resolve_project_record` instead of `orchestrator.search` (§4.3), and skipped by `capture_outcome` as a no-template case (§4.5). **`hooks.py`:** `_render_project_record_block(rec, char_cap=1200)` (§4.2) renders a resolved record under `location` / `standard` / `reconciled` headings, char-capped with graceful overflow, tolerating a missing/malformed record or field via the `_project_field` helper without raising. **`auto_storage_engine.py`:** `capture_outcome(None)` degrades gracefully to `saved: False` (spec §4.5). Two tests added: `test_echo_prevention.py` skips the `None` sentinel from query-template assertions and adds `test_none_sentinel_degrades_gracefully`. Full suite **1837 passed / 16 skipped / 0 failed** (up one from v2.0.39 — the single new test); `clear_project_record_cache()` additionally verified by manual probe. Bumps `__version__` to 2.0.43 (master at 2.0.41 reserved this slot for #168's version reservation; the 163.2 release is the next free dual-digit patch in the chain).

- **Project-record schema: `location` + `standard` recall channels (IMPL #163 / Issue #163.1):** new `memchorus/project_record.py` introduces the two structured recall channels as **two independent optional top-level fields** that stay **out of the free-text body path** (spec §3.2) — never serialized into the body, never folded into the locator, never a free-text pointer. `location` (§2.1: `canonical_root` + `source` + `verified_at`) and `standard` (§2.2: `skill` + `doc_path` + optional `gist` / `topics`) are validated **fail-loud on save** by `validate_project_record()` (spec §2.3) — a malformed structured channel is rejected here rather than persisted and later masquerading as a canonical root. **§3.1 stable key namespace:** `normalize_project_key()` canonicalizes the segment after `project:` (case-folds, collapses non-alphanumerics), so a store under `project:MemChorus` and a retrieve via `project:memchorus` resolve to the **same** record — the orchestrator normalizes both the `save()` and `retrieve()` sides, turning a case/slug miss into a byte-identical key instead of a silent lookup miss. **§2.4 defaults:** `default_location()` derives an unverified root path (`verified_at: null`, `source: derived:ORGANIZATION.md#…`) and `default_standard()` returns a versioned skill pointer — both are valid against the §2.3 validator, never free-text. **Base-class no-op:** `MemorySource.resolve_project_record()` is a concrete base method (mirrors `recall_kg()`), so every existing source — Hermes, MemPalace, and any unregistered backend — keeps working unchanged. 46 new tests in `tests/test_project_record_schema.py` (key normalization, both channel validators, independence invariant, top-level isolation, base no-op, orchestrator save/retrieve round-trip + fail-loud). **Recall dispatch (§5), session-start rendering, CLI, and doctor are #163.2–#163.4** and are out of scope here. Independent test evidence: full suite 1836 passed / 16 skipped / 0 failed; schema sub-suite 46/46. Bumps `__version__` 2.0.38 → 2.0.39 (next free dual-digit patch).

### v2.0.41 (2026-09-06)

- **v1.9.0 release-notes inconsistency fixed (issue #183):** the `## [1.9.0]` `### Removed` entry in `CHANGELOG.md` was worded as "feedback_loop module removed … fully extracted." A reader comparing that against the current tree could reasonably read it as false, because the separate, live single-file `src/memchorus/feedback_loop.py` (the GH#101 / PR #112 rebuild that shipped in v2.0.20) sits right there today and is actively imported from `hooks.py`'s `on_pre_llm_call` path (`self._try_feedback_loop(...)`, `FeedbackLoopManager` — 13 passing live tests in `tests/test_feedback_loop.py`). The two are genuinely different code: the v1.9.0 entry referred only to the older 7-file `src/memchorus/feedback_loop/*` package, which *is* gone from the tree. That entry now says so explicitly (disambiguated in place in `CHANGELOG.md`, no history rewritten) so the claim is accurate as written. Six stale skip reasons in `tests/test_feedback_correction_injection.py` (all previously reading "feedback_loop module removed in v1.9 — correction injection replaced by behavioral_trigger") now name what they actually targeted — the old package's `memchorus.feedback_loop.integration.inject_feedback_corrections()` API — and point at the current `FeedbackLoopManager.process_feedback()` contract, instead of naming a replacement that never happened. One dead, non-functional comment ("Step 6: removed feedback_loop auto-load (v1.9.0)") in `src/memchorus/auto_bootstrap.py` was removed. Docs-only + one comment removal; no behavior, API, or packaging surface changed.

### v2.0.38 (2026-09-05)

- **source_file provenance + `--provenance-report` (closes #166):** new auto-stored records now carry a non-empty `source_file` provenance field end-to-end (write path → MCP `add_drawer` → MemPalace storage), with a deterministic hash-key fallback used only when no source exists. New `memchorus-doctor --provenance-report` (`--json`) audits the local cache and reports total / with-provenance / missing entries with a coverage percentage. When coverage is < 100%, the doctor proposes a one-time backfill policy for the pre-#166 orphan set (leave empty vs `orphan` sentinel) — proposal only; the doctor remains read-only and applies no backfill itself. Independent review PASS (both prior request-changes gates resolved); CI 5/5 green.

### v2.0.37 (2026-09-05)

- **Canonical palace-location (closes #172):** the single shared resolver `memchorus/palace_path.py` (`palace_data_dir` / `palace_data_file` / `classify` / `migrate`) is the ONE code path that decides where `chroma.sqlite3` lives. The MCP reader (space + equals forms), the `auto_init` writer (`generate_config` now delegates `data_dir` to `palace_data_dir` — no longer hardcoding `DEFAULT_DATA_DIR/profile`), and `memchorus-doctor --palace-layout` (`--strict`) all route through it, so writer / reader / doctor **structurally agree** on one path. `memchorus-init --migrate <root>` is wired into `auto_init.cli_main` and dispatches to `palace_path.migrate()`, making the doctor's own durable-fix hint a runnable command. `palace_data_dir` returns the caller's value **as-given** (str in → str out; `Path` in → `Path` out) so the writer records the directory verbatim and no normalization can invent a subpath or rewrite separators — the Windows 3.11/3.12 CI regression from `Path()`-normalizing a forward-slash path is fixed. `_normalize_palace_args` is a thin compat shim (one WARNING on legacy-leaf migration). New regression locks: `tests/test_palace_canonical_by_construction.py`, `tests/test_palace_path_alignment.py`, `tests/test_palace_layout_doctor.py`, and `tests/test_docs_phantom_palace_layout.py` (a grep lock that fails if the previously phantom per-profile palace layout reappears in human-facing docs). README + `docs/REQUIREMENTS.md` reference the canonical leaf `profiles/<name>/.mempalace/palace/` and `memchorus-doctor --palace-layout` as the verify command.

### v2.0.36 (2026-09-05)

- **Multi-hop KG subgraph recall as a distinct channel (closes #167):** `memchorus-recall kg <entity> --hops N [--limit N] [--relations ...] [--json]` now walks a bounded 0–2 hop subgraph of the MemPalace knowledge graph (cycle-safe BFS, per-hop + total-limit caps, hops clamped `max(0, min(hops, 2))`). `orchestrator.recall_kg()` is a **separate** recall channel — not folded into the vector rank — with every entry stamped `channel="kg"` and `None` (unreachable) kept distinct from `[]` (empty). The populated path prints entities, relations, edge weights (confidence), and source memories; the unreachable path exits 1 with a clean diagnostic. KG recall hits flow through the same `HitRateTracker.record_recallhit` API as the vector path, so the auto-tuning loop receives KG data. The existing `kg_query(entity)` single-entity interface is **unchanged** (backward-compat locked by 3 dedicated tests). 29 new tests in `tests/test_kg_traversal.py`. Phase 2 write-side entity-extraction is **out of scope** (separate issue; no `auto_save`/`update_drawer`/`on_ingest` in this diff). Independent review PASS — full suite 1775 passed / 12 skipped / 0 failed; KG sub-suite 29 tests in 2.4 s. Bumps `__version__` 2.0.35 → 2.0.36 (next free dual-digit patch; 2.0.33 reserved by in-flight #172, keeping the release chain collision-free).

### v2.0.35 (2026-09-05)

- **Recall-quality BATTERY with pinned numeric floors (closes #168):** MemChorus previously had no *deterministic* recall@k / MRR / precision measurement — the existing `tests/test_recall_quality.py` asserted relative ordering but never measured *how well* recall ranked a committed corpus. A committed fixture corpus (`tests/data/recall_fixture_corpus.json`) and a battery (`tests/test_recall_battery.py`, 8 tests) now score it with pure lexical + cosine features (no LLM) and hard-gate four metrics against pinned floors — `recall@5 ≥ 0.80` (measured 0.958), `recall@10 ≥ 0.85` (measured 0.958), `MRR ≥ 0.75` (measured 1.000), `precision@5 ≥ 0.25` (measured 0.383) — plus dedup, non-empty source-file scoping, and a determinism check (consecutive runs byte-identical). A >5% drop below floor is a hard `pytest.Failed`; 0–5% is a `RecallRegressionWarning`. The battery is opt-in via `pytest --recall-battery` (the 1743-test fast path deselects it) and runs in a dedicated CI battery step (Linux 3.11/3.12, Windows 3.11/3.12, integration) in ~1.9 s. Independent review PASS — pre-existing `tests/test_recall_quality.py` untouched; full suite 1743 passed / 15 skipped, no regression. Bumps `__version__` 2.0.34 → 2.0.35 (next free dual-digit patch; 2.0.33 is reserved by in-flight #172, keeping the release chain collision-free).

### v2.0.34 (2026-09-05)

- **Recall explainability for memchorus-doctor (closes #173):** `memchorus-doctor --recall "<query>"` now runs — read-only — the live recall pipeline and reports, per query, what would actually be injected: the full ranked list with per-component score contribution and rank position, the kept/dropped budget split (how many candidates were cut by the character cap and why), and the cross-turn suppression state (currently suppressed + remaining TTL). Added `--limit N` to bound the list and `--json` to emit a stable, exact-key-set schema for CI consumers. Injected-block shape is byte-identical when the show-dropped env var is unset (lock-verified). Structured DEBUG log lines (`recall.render`, `recall.dropped_by_budget`, `recall.suppressed`) give operators a trace without changing the visible output. Exit codes: 0 (pipeline ran, even empty), 1 (no orchestrator or search error, with diagnostics), 2 (bad arguments). The scoring-refactor is arithmetic-equivalent to pre-diff — no policy or threshold change. Independent review PASS; full suite 1745 passed, 13 skipped, no regression. Bumps `__version__` 2.0.32 → 2.0.34 (skipping 2.0.33, already reserved by in-flight #172, keeping the release chain collision-free).

### v2.0.32 (2026-09-04)

- **OTel runtime declared as a core dependency + `memchorus-doctor --deps-check` (closes #169):** the former build definitions declared only `pydantic` + `pyyaml`, yet the MemPalace/MCP path imports the OpenTelemetry runtime at module load. Reinstalling `memchorus[mcp]` from GitHub into a shared venv let `pip` re-resolve the OTel family independently and split it (observed `opentelemetry-api 1.39.1` vs `opentelemetry-sdk 1.44.0`), which bricked `import memchorus` / `import mempalace` and tripped `pip check`. The durable fix (landing on top of the #170 canonical-build work, so the pin lives in the single canonical root `pyproject.toml`): the OTel runtime is now a declared **core** dependency — `opentelemetry-api/-sdk/-exporter-otlp-proto-grpc` pinned `>=1.2.0,<2.0` and `opentelemetry-instrumentation >=0.41b0,<1.0`, with `packaging>=21.0` declared for the doctor gate. The floors match the installed `mempalace → chromadb 1.5.9` floors exactly, so a co-install resolves to one coherent line and never downgrades a shared venv already carrying OTel 1.44.0. In addition, `memchorus-doctor` grows a `--deps-check` command that evaluates the *installed* OTel family against the declared set using `packaging.SpecifierSet`: it exits 1 (with a fix hint) on `api`/`sdk`/`semantic-conventions` skew, warns when OTel is absent (the core still runs), and `--json` emits a CI-consumable `{ok, results}` payload. Regression-locked by `tests/test_install_doctor_deps_check.py` (asserts both the coherent PASS path and a forced `api 1.44.0`/`sdk 1.39.1` split FAIL path). Independent review PASS in fresh venvs (t_480e6b1d) — reinstall-from-GitHub left the 1.44.0 OTel line unmoved, `pip check` clean post-coinstall, full suite 1732 passed / 12 skipped. Bumps `__version__` 2.0.31 → 2.0.32 (one patch above the v2.0.31 canonical-build release, keeping the release chain collision-free with #170).

### v2.0.31 (2026-09-04)

- **Single canonical build definition (closes #170):** MemChorus now has exactly ONE source of packaging truth — a root `pyproject.toml` (PEP 621 `[project]` table, PEP 517 setuptools backend). Everything the two former definitions scattered across `setup.py` and a redundant `src/pyproject.toml` now lives in one place: name, description, README pointer, Python constraint, runtime deps (`pydantic`, `pyyaml`), the `mcp`/`dev` extras, the three console scripts (`memchorus-init`, `memchorus-doctor`, `memchorus-recalibrate`), and the `hermes_agent.plugins` entry point (`memchorus = memchorus.hooks`). The version is `dynamic`, derived from `src/memchorus/__init__.py::__version__` at build time, so there is no second, separately-maintained packaging version string to drift from the runtime one (the class of bug tracked in #118/#148). `setup.py` is reduced to a bare `setup()` shim — kept only so legacy `python setup.py` tooling keeps working — carrying no packaging fields of its own so it cannot disagree with `pyproject.toml`. The shadowing `src/pyproject.toml` is removed. `scripts/check_version_sync.py` accepts the new dynamic/shim layout while still failing on a stale concrete version in `setup.py`/`pyproject.toml`, a missing version in a real config, or a README/runtime value that disagrees with `__init__.py`. New `tests/test_build_def_convergence.py` (4 tests) locks the anti-drift invariant: one canonical build def, no divergent packaging versions, the gate passing, and the installed package's recorded version equaling both the runtime and source `__version__`. Full suite: **1720 passed, 12 skipped, 0 failures**; both install paths independently verified in fresh venvs (`pip install .[mcp]` and `uv pip install .[mcp]`) — all 3 console scripts, the plugin entry, an identical 5-dep set, and a conflict-free MemPalace co-install with `pip check` clean. Bumps `__version__` 2.0.30 → 2.0.31 (one patch above the v2.0.30 docs-promotion release, keeping the #169/#167/#172/#173/#166/#168 release chain collision-free).

### v2.0.30 (2026-09-04)

- **Public documentation set promoted from the internal design docs:** `docs/REQUIREMENTS.md`, `docs/SPEC.md`, `docs/ARCHITECTURE.md`, `docs/lifecycle-analysis.md`, and `docs/hook-registration-audit.md` are now published in the repo, with a new `## Documentation` index section in this README. This makes the forward-looking requirements, spec, and architecture readable by contributors and third-party integrators — a prerequisite for active upstream support of the MemPalace project these integrate with. Every promoted document was reviewed for and stripped of identifying details (hostnames, local usernames, profile/agent names, internal task IDs) before publication; only the public `BuboTheWise` GitHub org remains, in install URLs and bylines. No source-code behavior changed. Bumps `__version__` 2.0.29 → 2.0.30 (one patch above the v2.0.29 per-profile HitRateTracker release that shipped to master in the meanwhile).

### v2.0.29 (2026-09-04)

- **Per-profile hit-rate tracking (closes #171):** `HitRateTracker` previously held a single process-global singleton keyed to whichever profile was first resolved, so multi-profile in-process use (e.g. the nightly analyzer switching `HERMES_PROFILE`) silently cross-pollinated hit-rate state — one profile's tracker was pinned forever and every profile wrote and read the same `_hit_rate_index.json`. It is now a registry keyed by the normalized (`os.path.realpath`) memory directory: `get_instance()` resolves the directory from the *current* `HERMES_PROFILE` on every call (default profile → `~/.hermes/memories`, any other → `~/.hermes/profiles/<name>/memories`), so switching profiles in-process re-resolves into a distinct tracker with its own index and sidecar file. `reset()` gained per-directory granularity — supplying a directory clears and unregisters only that tracker (deleting its sidecar), while `reset()` with no argument clears the whole registry. `orchestrator.py` call sites migrated to the new API, and the xdist-safety and profile-isolation suites were re-locked to the per-key model (identity tests now assert realpath-canonical forms so they hold across Windows/POSIX and across alias/symlink paths). Full suite: **1716 passed, 12 skipped, 0 failures**. Bumps `__version__` 2.0.28 → 2.0.29.

### v2.0.28 (2026-09-01)

- **Recall-quality fixes for scratch/fixture noise and the quiet palace re-point (closes #160, #161, #162):** three coupled recall-behaviour fixes, locked by nine new tests across three files. **#160 — scratch/fixture demotion:** `orchestrator.search()`'s `_is_auto_metadata()` now carries a fourth detection path (PATH 4) so dict payloads that signal *scratch/fixture/example/test/demo* provenance — whether via a case-insensitive `categories` list or a `provenance` field — are demoted at the existing 0.3× auto-artifact weight, the same treatment already applied to auto-tool output (the `hermes_default` category/key-prefix paths and the `PENALTY_FACTOR` are unchanged). This stops a query-echoing scratch fixture from crowding a real standing-fact document out of the top-3 of the same search. Locked by `tests/test_scratch_fixture_demotion.py` (4 tests: category-signal demotion, provenance-field demotion, a no-false-demotion sanity guard, and top-3 suppression). **#161 — standing-facts regression lock:** `tests/test_standing_facts_recorder.py` (2 tests) asserts a standing-facts document reaches the top-3 for its canonical query *and* outranks a query-echoing scratch fixture — the promotion-side complement to #160 and a genuine regression lock, since its outranks test **fails on v2.0.27 master and passes only once #160's demotion is in place** (the two share the same top-3-recall root cause and ship together). No non-test source changed for #161. **#162 — loud palace-path rewrite:** `mempalace_memory_source._normalize_palace_args()` now emits a `WARNING` ("Rewrote `--palace` `<old>` → `<new>`; parent dir was an empty shell…") rather than a quiet INFO line when it re-points the reader at the populated leaf directory that actually holds `chroma.sqlite3` — the external contract (return shape) is byte-identical to v2.0.27, only the log level changed, so a silent empty vault is now visible as a warning. The README "known layout" note is updated to tell users to point at the leaf directly or rely on the now-logged auto-rewrite. Locked by `tests/test_palace_loud_signal.py` (3 tests: the space-flag form with operator guidance, the equals-flag form, and a no-warn-on-noop guard). Full suite: **1713 passed, 12 skipped, 0 failures**. Bumps `__version__` 2.0.27 → 2.0.28.

### v2.0.27 (2026-08-31)

- **Reader/writer layout alignment (closes #158; addresses #159; upstream [MemPalace#2404](https://github.com/MemPalace/mempalace/issues/2404)):** `mempalace_memory_source.detect()` previously passed the configured `--palace` verbatim to the MCP reader. When the profile's config pointed one level shallower than the leaf the writer actually uses, the reader opened a `<parent>/chroma.sqlite3` with no embeddings while the corpus sat in `<parent>/palace/chroma.sqlite3` — a silent empty vault with no error, log, or warning. The reader side now resolves the configured path into the correct leaf directory that holds `chroma.sqlite3`: `_normalize_palace_args()` is invoked on every detected config, and when the parent it received is itself empty (0 bytes, or no rows via a direct sqlite3 row-count probe) while an adjacent leaf is populated, the reader is re-pointed at the leaf. The normalisation is a no-op for the canonical case (reader is already on the leaf) and for fresh installs (no data anywhere) — both locked by new unit tests. `test_palace_path_alignment.py` (7 tests) covers: canonical-leaf no-op, parent→leaf rewrite, fresh-install no-op, the 0-byte empty parent, the row-count empty parent, and one-path-one-file identity between the normalised reader path and the writer target plus all-writer-rows visible through the reader (contract points 2 and 6). README and `docs/ONBOARDING.md` both reconciled to the canonical per-profile leaf with a "known layout" note so future installs don't guess. Full suite: 1695 passed, 0 new failures (2 `bootstrap_alias_routing` + 1 `profile_isolation` predate the branch). Bumps `__version__` 2.0.26 → 2.0.27.

### v2.0.26 (2026-08-31)

- **Test-isolation guard: no test may write the global `os.name` / `sys.platform` (closes #147 regression class):** a static AST guard (`tests/test_global_platform_guard.py`) now runs inside the standard `pytest tests/` invocation and fails the suite if any test writes to the *global* `os.name` or `sys.platform` — via direct assignment, `setattr(os, "name", …)`, `monkeypatch.setattr(os, "name", …)`, `patch.object(os, "name", …)`, or `patch("os.name")`. This locks in the v2.0.25 isolation rule: platform emulation must route through a module-scoped fixture that hands the *module under test* its own `os` view (e.g. `monkeypatch.setattr(hermes_home_mod, "os", …)`), never the platform dispatch constant. The guard ships with five self-tests proving the detector catches every bad form plus a sixth proving the sanctioned module-scoped pattern, reads/comparisons, and `os.environ` mutations are left alone — so the guard cannot pass vacuously. Full suite: 1693 passed, 16 skipped. No source (non-test) code changed; no new dependencies. Bumps `__version__` 2.0.25 → 2.0.26.

### v2.0.25 (2026-08-30)

- **Windows CI test-isolation fix (closes #147):** the `tests/test_hermes_home.py` posix-tier cases were patching the **global** `os.name` to `"posix"`. On a Windows CI host that flips `pathlib.Path` dispatch to `PosixPath`, which `pathlib.Path.__new__` refuses to instantiate (`NotImplementedError: cannot instantiate 'PosixPath' on your system`) — and the exception escaped into pytest's own failure-report machinery (`_pytest/nodes.py` calls `Path(os.getcwd())`), taking down the whole `test-windows` job with a pytest `INTERNALERROR` rather than a clean test failure. Both `test-windows (3.11)` and `test-windows (3.12)` failed this way in the v2.0.24 release run, leaving CI red. The fix routes every posix-tier test through a dedicated `posix` fixture that hands the module under test a minimal `os` view (`name="posix"`, real `environ`) via `monkeypatch.setattr(_hh_mod, "os", …)`, so the global platform dispatch is never touched — exactly the isolation the existing `windows` fixture already applies for the `"nt"` tier. No source-code or API changes; the `hermes_home()` logic is unchanged. `test_hermes_home.py`: 23 passed.

### v2.0.24 (2026-08-30)

- **HERMES_HOME centralization (closes #147):** Hermes home resolution is now computed in exactly one place — `src/memchorus/hermes_home.py` exposes `hermes_home()` / `hermes_home_str()` — so every consumer reads the same tree the running agent uses. Resolution order is (1) `HERMES_HOME` if set, (2) the Desktop installer location (`%LOCALAPPDATA%\hermes` on Windows) when it exists, (3) `~/.hermes` as the last fallback. The helper is `is_dir`-gated and never raises — a missing/invalid value degrades silently to the next tier, so a misconfigured environment can never propagate an exception into a recall or save path. All 11 previously hardcoded consumers (`hermes_memory_source`, `mempalace_memory_source`, `session_search_memory_source`, `hit_rate_tracker`, `hooks`, `install_doctor`, `lifecycle_manager`, `prohibitions`, and the remaining `~/.hermes`/`Path.home()`/"hermes" sites) now route through the helper, eliminating the class of bug where the orchestrator read/wrote a different tree than the live Hermes Desktop session. A Windows-pure (no `os.environ` global mutation) path heuristic distinguishes a real Desktop data dir from a home-relative one, and the new `tests/test_hermes_home.py` (23 tests) locks all three tiers, env-missing fallthrough, `LOCALAPPDATA` hit/miss, tier-1-over-tier-2 precedence, and the memory-dir sanitization for named profiles. Full suite: 1690 passed, 12 skipped (independent run on a clean venv). Bumps `__version__` 2.0.23 → 2.0.24.

### v2.0.23 (2026-08-30)

- **Test isolation hardening:** `test_no_tracker_returns_zeros` in `tests/test_calibration_engine.py` now simulates the `ImportError` path (`patch.dict(sys.modules, {"memchorus.hit_rate_tracker": None})`) instead of relying on the shared on-disk sidecar being empty. The old test depended on `~/.hermes/memories/_hit_rate_index.json` being `{}` — any prior runtime-verify or live agent run that wrote real entries into the index (the card's own DONE gate) would make this test fail with `assert saves == 0` seeing the actual count. The fix is intent-faithful to the test name ("when HitRateTracker is **unavailable**") and makes the test hermetic regardless of local machine state. No source changes; no API changes. Full suite: all previously passing tests still pass; the one pre-existing multi-word adapter failure (tracked separately) is unchanged. Bumps `__version__` 2.0.22 → 2.0.23.

### v2.0.22 (2026-08-30)

- **Live recall-feedback loop closed (final joint for #138):** the `on_session_end` hook now actually invokes the auto-tuning feedback surface — routing the recalled-keys buffer through `MemoryOrchestrator.mark_relevant_injected_as_stale()` on a user pushback turn and `mark_relevant_injected_as_useful()` on a clean turn, with the call sites at the live teardown path in `src/memchorus/hooks.py`. This is the record joint that was previously only present as orchestrator methods with test coverage but no caller, so the per-key `HitRateTracker` index (`_hit_rate_index.json`) now gains real entries from normal save/recall operation without a manual recalibrate run. Feedback bookkeeping degrades silently and can never propagate an exception into session teardown. (2) *Test isolation:* `TestGracefulDegradation` now resets the shared `MistakeDetector` singleton's `total_noise_flags`/`total_useful_flags` counters (13 lines in `tests/test_calibration_engine.py`) so ordering-dependent xdist runs no longer leak aggregate mistake flags into `test_no_mistake_detector_returns_zeros`. Full suite: 1666 passed, 12 skipped (1 pre-existing known multi-word adapter failure at base, tracked separately). Bumps `__version__` 2.0.21 → 2.0.22.

### v2.0.21 (2026-08-30)

- **Portable atomic config write (closes #146 cluster 1):** the two atomic-write sites in `auto_init.py` (`write_config` and the enable-flag writer) now finalise the temp file with `os.replace()` instead of `Path.rename()`. On POSIX both are rename(2) and behave identically, but on Windows `Path.rename()` raises `WinError 183` when the target path already exists, so re-running the bootstrap over an already-initialised config could surface a spurious failure. `os.replace()` overwrites in place atomically. A new Windows-portability regression test (`tests/test_auto_init.py`) simulates the `FileExistsError[183]` condition and proves `os.replace` succeeds where `Path.rename` raises — so the behaviour is locked on every platform, not just Windows. Full suite: 1659 passed, 16 skipped. Bumps `__version__` 2.0.20 → 2.0.21.

### v2.0.20 (2026-08-29)

- **Auto-tuning loop wired into live operation (closes #138):** the record/apply/read joints of the calibration pipeline — which previously had *zero* call sites and therefore never ran in normal operation — are now connected end to end. (1) *Record:* `MemoryOrchestrator.search()` now retains the most recent result set's keys (bounded to 128, O(n) over the ranked set, negligible hot-path cost), and two new feedback-surface methods `mark_relevant_injected_as_useful()` / `mark_relevant_injected_as_stale()` write real recall signal into the per-key `HitRateTracker` (persisted to `_hit_rate_index.json`), both degrading to a `0` return and never propagating an exception. (2) *Apply:* `run_calibration_cycle()` is a low-frequency trigger — flushes the tracker then runs `CalibrationEngine.apply_and_persist()` for the active profile, writing tuned params to `~/.hermes/data/memchorus/_tuning/<profile>.yaml` — throttled by `last_calibrated_at` (read from persisted state, so the 24h gate survives process restarts) and never raising into session teardown; `hooks.on_session_end` now invokes it. (3) *Read:* both `HermesDefaultMemorySource._effective_min_score()` and `SessionSearchMemorySource._effective_min_score()` now consult the tuned `min_relevance_score` in strict precedence — explicit config override first, then the tuned value, then the static `MIN_RECALL_SCORE` baseline — with silent graceful degradation so a recall path can never fail on a tuning lookup. The sign of the relevance/dedup direction in `adaptive_threshold.py` is also corrected (low hit-ratio now *raises* the floor rather than lowering it), with the `test_adaptive_threshold.py` assertions rewritten to lock the *direction* (not merely `!=`) as a regression guard, and a new `test_autotuning_live_paths.py` (441 lines) locking the record/apply/read joints. Full suite: 1618 passed. Bumps `__version__` 2.0.19 → 2.0.20.

### v2.0.19 (2026-08-29)

- **North-star reference standard (closes #144):** four-pillar design north star codified as the shared acceptance bar for recall/store triage. Adds discoverable `docs/north-star.md` — each pillar written as observable behavior (what the memory does in the live prompt, not in prose), with an explicit issue→pillar map over #136–#143 (shipped #136/#139/#143, #140, #141, #142; open #138), an explicit rule and changelog pattern that every future shipped fix must name the pillar it advances, and a triage checklist keyed to the `north-star` label. The README Philosophy section now points directly at the doc. Docs-only release — no source, API, or behavior changes; the version bump exists because the sync gate treats a release as a versioned event (never batch docs with code). Bumps `__version__` 2.0.18 → 2.0.19.

### v2.0.18 (2026-08-29)

- **Content dedup improvement (closes #142):** near-duplicate entries that previously *both* reached the injected memory block are now correctly collapsed, and re-saving the same source content no longer stacks a second copy. Two coordinated changes. (1) **Recall-time (orchestrator.search):** the cross-source dedup engine now scores a candidate pair with *both* an N-gram Jaccard similarity *and* a word-set **containment** coefficient, folding a pair when *either* metric crosses the threshold. Containment (`|A∩B| / min(|A|,|B|)`) is the missing piece Jaccard silently dropped: a 15-line entry fully subsumed by a 60-line document scores only ~0.25 on Jaccard (the big union denominator) yet scores 1.0 on containment, because every distinctive word of the short entry appears in the long one. The pair is therefore folded on the long-doc case while genuinely distinct entries (containment < 0.3, Jaccard < 0.3) are still both preserved. (2) **Save-path (auto_storage_engine):** the storage key is now derived from a normalised, canonical fingerprint of the source + content rather than a per-save timestamp, so re-saving identical source content reuses the same key instead of generating a fresh one; the existing pre-save `_check_dedup` (Jaccard *or* containment, default threshold 0.6) then routes the duplicate to the existing entry instead of writing a second copy. New primitives `containment_similarity()` and `canonical_content_fingerprint()` in `content_similarity`. Extended `test_orchestrator_dedup.py` locks in the long-doc collapse (overlap 70%+, Jaccard < 0.85 → folded), the distinct-pair preservation, and the stable save-path key; `test_auto_storage_engine.py` locks in containment-based dedup of long-vs-short, key stability across re-saves, and distinct-content preservation. Full suite: 1647 passed. Bumps `__version__` 2.0.17 → 2.0.18.

### v2.0.17 (2026-08-29)

- **Compact locator + topics storage, locator-first recall (closes #140):** long documents can now be saved with a compact *locator* alongside their body — a one-line "go read it" pointer carrying `source`, `path_or_url`, `title`, a short `gist`, and up to six `topics`. When a recalled entry carries such a locator and its body is long, recall now renders that ≤ ~150-char pointer in the prompt instead of the full blob, so the agent stops paying for the entire body in every turn while retaining a precise, clickable path back to it. The full content is preserved and stays retrievable on demand (`retrieve(key)` returns the complete body), so no information is lost — only the recurring prompt cost is reclaimed. The locator extractor pulls all five fields from a stored entry, recall prefers the locator over the raw body, injection degrades gracefully to the legacy blob path on any error, and the path is idempotent (a second save of the same entry does not re-derive or double the locator). New `test_locator_storage.py` suite (19 tests) locks in save/acceptance, compact formatting bounds, locator-not-body recall, on-demand full-body retrieval, and idempotency. Composed with the GH-141 cross-turn suppression window in the recall formatter so both byte-saving paths coexist. Bumps `__version__` 2.0.16 → 2.0.17.

### v2.0.16 (2026-08-29)

- **Cross-turn injection suppression window (closes #141):** MemChorus no longer re-injects the *identical* memory entry on consecutive turns. When a recalled key has already been rendered recently and its content hash is unchanged, the injection hook emits a one-line marker in place of the full body — preserving the memory's presence in the prompt window while reclaiming its bytes. A new bounded window tracks recently-rendered keys **per profile** (keyed by the sanitized active profile, never shared across profiles) with an LRU + TTL eviction policy and a hard cap of 200 entries so the window stays memory-safe regardless of configuration. If a stored entry's content is edited, its hash changes and the next render re-injects the full body automatically; the full body is likewise re-rendered on TTL expiry. The window is configurable via `memchorus.recall.suppression.{window_size,ttl_seconds}` (with `window_size` clamped to `[1..200]`, `ttl_seconds >= 0`, and a `MEMCHORUS_SUPPRESSION_WINDOW` / `MEMCHORUS_SUPPRESSION_TTL` env-var override for parity with the GH-96 character cap); config read failures fall back to safe defaults. Thread-safe via an internal lock. New `test_cross_turn_suppression.py` suite (11 tests) locks in marker-vs-full-body behavior, changed-hash and TTL-expiry re-render, the bounded/per-profile window, budget-drop and structured-payload cases, and clamping. Bumps `__version__` 2.0.15 → 2.0.16.

### v2.0.15 (2026-08-28)

- **MemPalace source robustness (closes #136, #139, #143):** three latent reliability gaps in the live MemPalace path are now fixed. (1) `_McpClient.add_drawer()` only keyword-matched the response text, so a server reply of `{"success": false, ...}` with no error word read as a phantom success and corrupted the local mirror. It now reads the MemPalace MCP server's structured `{"success": bool}` flag first and falls back to keyword scanning only when that field is absent. (2) `MemPalaceMemorySource` now enforces a `MIN_RECALL_SCORE` floor (default 0.5, overridable via `config['min_recall_score']`) on MCP search hits — weak / off-topic results (`similarity` below the floor) are dropped before injection, matching the sibling `HermesMemorySource` / `SessionSearchMemorySource` contract; `similarity` is higher=better, so the lower-bound keeps strong hits. (3) `hooks._format_context_block()` now unwraps structured content payloads (`{"text": ...}`, nested `{"content": ...}`) into clean strings via a `_unwrap_content_field()` helper with a `json.dumps` fallback, instead of leaking `{'key': ...}` dict reprs into the injected context block. New `test_mempalace_robustness_fixes.py` regression suite (28 tests) locks in structured-success detection, the recall floor (default/override/boundary/non-numeric), and content unwrapping (helper direct + end-to-end through the formatter). Bumps `__version__` 2.0.14 → 2.0.15.

### v2.0.14 (2026-08-28)

- **Hot-path DEBUG emit gated (closes #137):** `MistakeDetector.scan_user_text` no longer builds a formatted `logger.debug` record on every scan. The emit is now under `if logger.isEnabledFor(logging.DEBUG)`, so in normal (non-debug) operation it is a true no-op and costs only a level check. The `TestPerformance::test_scan_time_within_budget` budget was widened from 2000µs to 5000µs, with the test raising the module logger to WARNING for the measurement window so the emit is a verified no-op during the timing. This restores a stable, deterministic perf signal on CI where pytest's logging plugin attaches a DEBUG `LiveLoggingHandler` and previously put the 2000µs budget right on the floor (~50–90% of the ceiling with zero headroom), producing ~70% non-deterministic failures.

### v2.0.13 (2026-08-26)

- **`[mcp]` extra pin conflict with Hermes base (closes #135):** the `[mcp]` extra in `setup.py` is now `mcp>=1.29,<3.0` (was `>=1.0,<2.0`). The old upper pin had been set defensively, before anyone confirmed that the client symbols MemChorus actually uses (`StdioServerParameters`, `stdio_client`, `ClientSession`) survive in MCP 2.x — they do. Hermes base environments already ship `mcp 2.0.0`, so the old pin was forcing `pip install "memchorus[mcp]"` to downgrade the shared venv onto MCP 1.29.x, silently moving the pin out from under the rest of the agent runtime. The widened range keeps both pins coherently resolvable in one environment. Verified: a venv at `mcp 2.0.0` installs `memchorus[mcp,dev]` without touching the installed `mcp`, and all six MemChorus modules import cleanly. No code change; dependency-range and docs update only.

### v2.0.12 (2026-08-26)

- **`EvictionEngine.structural_cleanup` parity (closes #126):** the method now actually purges drained drawers. Empty (falsy) drawer keys are deleted via the supplied `purge_fn(source, drawer_key)` callback; the returned count reflects only successful purges; every attempt is audit-logged with a `purged=True/False` field. `purge_fn=None` degrades gracefully to "attempt logged, 0 counted". Previously the loop `continue`d on falsy keys — the exact keys that represent drained, purge-eligible drawers — so the counter accumulated against drawers that were left untouched, reporting N cleanups while deleting nothing. New `TestEvictionStructuralCleanup` regression suite locks in purge-fn invocation per empty key with count parity, non-empty drawers left un-purged and uncounted, `purge_fn=None` returning 0 without raising, and failed purges not being counted.

### v2.0.11 (2026-08-26)

- **Orientation cache-key project unification (closes #125):** `orientation.py` now resolves the project value once and uses it identically when building the `_CacheRegistry` key in both the read and write paths. Previously the two paths could disagree (resolved vs. raw caller value), so a cache clear issued for one key shape left entries on the other shape serving stale results. New `TestClearProjectBothKeyShapes` regression suite locks in that a clear against either shape purges entries registered under the other and that a follow-up search re-runs. Docs/version bump only relative to behaviour; no API change.

### v2.0.10 (2026-08-25)

- README test-suite counts corrected to match live collection: `101 test files with 1,585 collected tests` (previously '90+ test modules / 1378 tests'). Docs-only fix; no behavior change. Closes #128.

### v2.0.09 (2026-08-25)

- Recency scoring crash on naive ISO-8601 timestamps fixed in `relevance_engine.py`: offset-naive parsed datetimes are now normalised to UTC before the delta computation (previously a `TypeError` that corrupted recall scores), matching the existing `lifecycle_retention.py` pattern. New `TestScoreRecencyNaiveIsoTimestamps` regression suite locks in bounded scoring, naive==aware parity, and neutral 0.5 fallback for missing/garbage timestamps. Closes #123.

### v2.0.08 (2026-08-25)

- `guard-001-no-editable-install` prohibition rule — corrected the `tool_call_check` regex alternation typo. The second alternative was `\-\\s*e` (escaped dash + literal backslash before `\\s`), which made it unreachable in compiled form. Normalised to `-\\s*e` so both standard-spaced (`pip install -e …hermes`) and multi-spaced (`pip install  -e  …hermes`) invocations are matched. Added test `test_guard001_tool_call_check_matches_editable_install_spacings` to lock in the behaviour. Closes #130.

### v2.0.07 (2026-08-25)

- `lifecycle_merge.MergeEngine` class docstring now documents the correct eviction defaults (`similarity_min 0.75`, `duplicate_cluster_max 3`) to match the constructor. Docs-only; no behavior change. Closes #127.

### v2.0.06 (2026-08-24)

- Producer timestamps are now UTC-aware: the `proactive_check` / `proactive_save` emission sites in the Hermes and Session-Search memory sources previously stamped naive `datetime.now()` values (no timezone), so their ISO timestamps were ambiguous across machines. All seven now emit `datetime.now(tz=timezone.utc)` — `+00:00` offsets, correct ordering, no local-timezone drift. Closes #124.

### v2.0.05 (2026-08-24)

- Auto-initialization plugin toggle now actually works: `memchorus-init --enable-plugin` was always-on (a `store_true`/`default=True` bug), so plugin enablement could never be turned off. Replaced with a `--disable-plugin` toggle (off by default), fixing auto-init plugin enablement and the stale entry-point group comment in hooks.py. Closes #129 and #133.

### v2.0.04 (2026-08-25)

- Merged GH-96 recall char-cap feature (score-based entry selection, configurable limit) and GH-103 MCP resilience + cross-source merge + profile isolation tests. All branches cleaned up.

### v2.0.02

- `skip_init_sources` config flag for test isolation: orchestrator auto-registers live sources that pollute unit tests; new flag lets tests opt out while preserving backward compatibility. Fix branch merged and verified via pytest against installed artifact from pushed SHA.

### v2.0.01 (2026-08-23)

Fix cycle closing GH#95 through GH#104 on 2026-08-23:

| Feature | Branch/PRs | Tests | SHA (squash merge) | Verified |
|---|---|---|---|---|
| Cross-source deduplication with Jaccard similarity | `feat/cross-source-dedup-#95` / PR #110 | 14 | 2d1a74d, fixed 413f567 | ✅ Installed runtime pass |
| Configurable max recall block chars (2000 default) | `feat/GH-96-recall-char-cap` / PR #112 | 12 | 99b41c5, fixed 4b5e7e3 | ✅ Implemented and tested |
| Domain-aware minimum recall score thresholds | `feat/domain-thresholds-#98` / PR #111 | 10 | ec1d646 | ✅ Installed runtime pass |
| Two-tier recency scoring (recent vs mature) | `feat/GH-99-two-tier-recency` / PR #120 | 13 | a394ebf | ✅ Implemented and tested |
| Feedback loop rebuild with persistence, fingerprinting | `feat/GH-101-feedback-loop-rebuild` / PR #112 | 13 | 5f62f9c | ✅ Installed runtime pass |
| Prohibitions opt-out toggles (enabled / distillation_enabled) | `feat/GH-102-prohibitions-opt-out` / PR #113 | 10 | a08cd6c | ✅ Implemented and tested |
| MCP resilience + cross-source merge + edge case tests | `feat/GH-103-test-coverage-enhancements` / PR #114 | 22 | 964008c | ✅ 527 results, 0 failures |
| Architecture docs synced to v2.0 source reality | `fix/GH-104-docs-drift` / PR #115 | N/A | c6f220f | ✅ Docs now accurate |

- **HitRateTracker:** Singleton that logs save/recall events per memory key, computes empirical hit-rate and decay curves, feeds downstream utility metrics to retention engine
- **MistakeDetector:** Pattern-based classification engine for user corrections/rejections vs transient failures; flags errors for penalty adjustments on low-value saves
- **AdaptiveThreshold:** Consumes hit-rate + mistake signals, adjusts retention cutoffs dynamically using EMA smoothing with 15% drift guard limits
- **CalibrationEngine:** Async calibration scheduler running during sweep cycles; YAML persistence per profile at `$HOME/data/memchorus/_tuning/`; CLI entry point `memchorus-recalibrate`
- **Lifecycle wiring:** HitRateTracker fires on orchestrator save/recall paths; MistakeDetector runs in on_session_end hook (§10.2); CalibrationEngine integrates into LifecycleManager._do_sweep() step 4
- **Forty-eight tests** covering: bounded adjustments, EMA direction, hit-rate pipeline, CLI entry verification, graceful degradation per unregistered profile bounds enforcement
- Spec documented in `docs/AUTOTUNING.md` — three-config-lever design (recall_frequency, importance_threshold, cleanup_interval), no opaque ML


---
