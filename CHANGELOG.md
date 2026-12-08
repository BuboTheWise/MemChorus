# Changelog

All notable changes to MemChorus will be documented in this file.

## [2.0.82] - 2026-12-08

### Fixed
- **deploy: source-of-truth repair (#370):** commits all unreleased Dec 7 fixes (#338/#340/#352/#355/#356/#359/#360) to repo and bumps version before v2.0.82 release

### Added
- **Standard-collection auto-provisioning on init (Issue #356):** `memchorus-init` now ensures the full standard collection set (drawers, closets, + the shared writer wings) exists for every profile up front, instead of only the collections a profile had already written to (lazy creation on write). A fresh profile previously lacked `memchorus_closets` and unwritten wings (glaux was missing both). The set is derived from `wing_isolation.SHARED_WRITER_WINGS` so it cannot drift, and provisioning degrades gracefully when the mempalace backend is not importable in the current interpreter. New `memchorus-provision` console script (`memchorus.auto_provision`) re-provisions a profile standalone.

### Fixed
- **glaux palace missing standard collections (Issue #356):** the profile's ChromaDB is migrated to the full standard set (`memchorus_drawers`, `memchorus_closets`, `memchorus_decisions`, `memchorus_general`, `memchorus_learning`, `memchorus_workspace`), closing the gap where closet + unwritten wings were absent.

## [2.0.81] - 2026-11-30

Release cut at master head `c62d8f4` closing the v2.0.70 → master release gap (Issue #342): every post-2.0.80 commit is now documented and shipped under one tag, with tag-push release automation in place.

### Added
- **Post-restore re-provisioning + session-start orientation (Issue #284 Issue B):** after a profile restore the provider re-provisions its sources on session start, and a session-start orientation pass reads the profile's orientation text from the profile home (config + palace resolved via `profile_home`, never a stale dev-checkout path).
- **Cross-profile wing-isolation write guard (GH-#304 / GH-#307):** a named profile's MemPalace palace carries a detection + `logger.warning` guard at the `add_drawer` write boundary for foreign wings (detection only, never blocks), with `wing_orphans` surfacing orphaned wings (GH-#305 / GH-#318).
- **MemPalaceMemorySource config-first palace root (GH-286):** the palace root now resolves config-first through the canonical `profile_home()` resolver instead of a hardcoded path.

### Fixed
- **Per-profile kg-path resolution (GH-#298 / #299 / #300):** `doctor fix --kg-path`, the doctor probe, and `recall --kg-path` all resolve the KG path per-profile through `profile_home`, removing the last dev-checkout absolute path from the read path.
- **wing_map keys pinned with profile prefix (GH-297):** `wing_map` now keys by `wing_<name>` per profile and stores its path under `profile_home`, eliminating cross-profile key collisions.
- **CLI shebang / Windows path / env handling (#306 / #308 / #309):** the console-script entry points use a portable shebang and Windows-safe path handling.
- **sync_turn thread leak (GH-#311):** the per-turn worker thread is now joined on the sync path so long sessions no longer accumulate detached threads.
- **recall-degrade contract (GH-#312):** recall failures now degrade loudly (explicit `degrade` reason + doctor probe E) rather than returning an empty result silently.
- **search limit clamp (GH-#315 / GH-#326):** oversized or invalid `limit` values are clamped to the canonical bound instead of leaking through to the store.
- **Pointer-key resolution + probe (GH-330 / #332, GH-331 / #333):** stored pointer entries resolve to a live target (or an explicit miss) and the probe reports which resolution path fired.
- **hermes_home boundary (#334) + HOME isolation (GH-324):** the `hermes_home()` resolver and the test HOME sandbox enforce a single boundary so a profile's home is never double-nested or leaked into the dev tree.
- **doctor interpreter pin (GH-323):** `doctor` resolves the interpreter for its probes through the active venv rather than the caller's `sys.executable`.
- **bootstrap routing.source (GH-325):** auto-bootstrap records the `routing.source` it acted on so a later audit can tell which surface triggered provisioning.
- **plugins.enabled boolean coercion (#335 / #344):** the `plugins.enabled` setting is coerced to a real bool (a string `"false"` no longer truthy-evaluates to enabled), with the contract documented.

### Changed
- **Removed the `pyproject` pin and the pytest `-n auto` xdist setting (Issue #343 / #345):** the suite now runs single-process and deterministic across Linux + Windows, with `test_surface_routing` and the bootstrap-routing suites pinned to run under the routing surface.
- **Behavioral Enforcement Spec + Requirements (docs):** the per-dev-process behavioral enforcement spec and requirements are now in-repo reference docs.

### Tests
- New / extended suites for every fix above: state_migrate (GH-#313), wing_isolation + wing_orphans, pointer-key resolution + probe, hermes_home boundary, HOME isolation, recall-degrade, search-limit clamp, and plugins.enabled coercion, plus CI hermeticity fixes for Windows.

Bumps `__version__` 2.0.80 → 2.0.81 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes). Cuts the v2.0.81 tag and adds tag-push release automation (`.github/workflows/release.yml`) per Issue #342.

## [2.0.80] - 2026-11-10

### Added
- **Per-profile state inventory & one-time migration (Issue #283):** two new import-safe, never-raising modules:
  - `memchorus.state_inventory` — `inventory_for_profile()`, `backup_paths_for_profile()`, `outside_home_entries()`, `in_home_outside_hermes_entries()`, `expand_portable_path()`. A single source of truth for every file/directory a profile reads or writes, gated to in-`$HOME`, out-of-`HERMES_HOME`, non-secret, existing paths, with parent/child dedup. `backup_paths_for_profile()` is the `MemoryProvider.backup_paths()` implementation, so the detector no longer double-walks the filesystem. `outside_home_entries()` feeds the `--migration` preflight with the paths Hermes cannot preserve. `expand_portable_path()` gives `${env:VAR}` / `${VAR}` / `~` parity with Hermes's config loader so a portable `--palace ${HERMES_HOME}/.mempalace/palace` resolves identically in both (acceptance criterion A7).
  - `memchorus.state_migrate` — `migrate_profile_state()` (idempotent, dry-run capable, preserves the source as `.bak` when the in-home destination is already authoritative), `legacy_sources()`, and a migration marker (`state_migrated.json`) so re-runs are no-ops. Moves `~/.mempalace/<profile>`, `~/.memchorus.yaml`, and `~/.memchorus-data/prohibitions.jsonl` into the profile home and rewrites the config's `data_dir`/`mempalace_home` to the in-home canonical dir.
- **`--migration` preflight wiring** in `auto_init`, `install_doctor`, and the provider integration: a one-time migration step and a portable-`--palace` resolution path that reports (rather than silently drops) state outside `$HOME`.

### Changed
- The tuning/calibration inventory entry now points at the real `data/memchorus/_tuning/` directory (YAML) rather than a non-existent `tuning.json`.
- `state_migrate` removes the now-empty legacy container directory (e.g. `~/.memchorus-data/`) after moving the file it held, so migration leaves no residue.

### Tests
- New `tests/test_state_inventory.py` (16 tests) and `tests/test_state_migrate.py` (18 tests): hermetic fake-`$HOME` trees covering the inventory categories, the secret / in-home / out-of-HERMES_HOME / existing-only / dedup filters of `backup_paths`, the `--migration` preflight reporting, `expand_portable_path` syntax, and the migrate happy-path / idempotency / dry-run / preserve-on-conflict / config-rewrite / never-raises contracts.

Bumps `__version__` 2.0.79 → 2.0.80 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

## [2.0.78] - 2026-11-09

### Fixed
- **Windows `msvcrt` unlock constant (Issue #268):** the Windows branch of the advisory-lock helper now calls `msvcrt.LK_UNLCK` (see CPython `PC/msvcrtmodule.c`) to unlock. The previous two attempts — `LK_UNL` and `LK_NLCK` — both raised `AttributeError` on Windows CI because those names are the CRT header identifiers, not the `msvcrt` Python API. `LK_LOCK`, `LK_RLCK`, `LK_NBRLCK`, `LK_NBLCK` were the acquire-path constants and already resolved, which is why the failure only surfaced on the unlock path and only on Windows.

## [2.0.77] - 2026-11-09

### Changed
- **Per-profile prohibitions default path (Issue #268):** with no `data_dir` override, `ProhibitionsManager.file_path` now resolves through the canonical `profile_home()` resolver (Issue #267) to `profile_home() / "data" / "memchorus" / "prohibitions.jsonl"`, so every profile owns its own file. The default profile lives under the base Hermes tree; named profiles nest under `profiles/<name>/`.

### Added
- **Atomic replace + advisory lock for `ProhibitionsManager.save()`/`load()` (Issue #268):** `save()` now writes a sibling `.tmp` then `os.replace()`s it (a same-filesystem rename — no torn/partial file on crash, inode swapped, no stray `.tmp` after clean save). `save()` takes an exclusive advisory lock, `load()` a shared one, serialising concurrent writes via a thin `fcntl.flock` (POSIX) / `msvcrt.locking` (Windows) contextmanager with **no new runtime dependency** and a non-reentrant design (the `load() → _seed_defaults() → save()` seed path releases the shared lock before the nested exclusive save, so it cannot self-deadlock).
- **Windows `msvcrt` lock constants pinned to the real CPython API (Issue #268):** the Windows branch now uses `LK_LOCK` / `LK_RLCK` / `LK_UNLCK` (see CPython `PC/msvcrtmodule.c`) — the CRT header names `LK_UNL` and `LK_NLCK` do not exist as `msvcrt` attributes and were the cause of the initial Windows CI failures (both the `LK_UNL` and `LK_NLCK` runs).

### Removed
- **Dev-checkout + legacy dot-dir default fallbacks (Issue #268):** the absolute developer-checkout path (`…/workspace/Code/MemChorus/data/…`) and the legacy `~/.memchoris-data` / `~/.memchorus-data` dot-dir fallbacks are removed from the default path resolution; the location is derived purely from the active profile, so running the suite and the operator's real home are never polluted. An explicit `data_dir` still wins.

### Tests
- New suite `tests/test_prohibitions_per_profile.py` (15 tests): per-profile default-path resolution (default + named, non-colliding), no dev-checkout fragment / legacy dot-dir fallback in the default or source, save-atomicity (no `.tmp`, inode change, valid JSONL, round-trip), and concurrent-writer completeness.

Bumps `__version__` 2.0.76 → 2.0.77 (dual-digit patch per X.Y.ZZ convention; version-sync `__init__.py` / README / `setup.py` / `pyproject.toml` passes).

## [2.0.76] - 2026-11-09

### Added
- **Single canonical per-profile config resolver (Issue #267):** see `README.md` `v2.0.76` changelog entry.

## [2.0.52] - 2026-09-10

### Added
- **Pre-push board-card gate (RELEASE #203 / Issue #203):** a mechanical `git pre-push` gate enforces that every PR-referencing commit (`(#N)`) carries a `Board-Card: t_<hex>` trailer pointing at a real, owned, non-archived Kanban card — closing the recurring "PR merged with an unowned board card" gap (IMPL #201 was the concrete instance). New module `memchorus/pre_push_gate.py` (pure, unit-testable decision logic + read-only board lookup via `$MEMCHORUS_KANBAN_DB` or `~/.hermes/kanban.db`), `.githooks/pre-push` dispatcher, `scripts/install-hooks.sh` idempotent installer, `tests/test_pre_push_gate.py` (20 tests, fixture-board, CI-safe). Local pre-push gate (CI hosts don't ship the operator's board). Skill `development-process` names the gate. Bumps `__version__` 2.0.51 → 2.0.52.

## [2.0.50] - 2026-09-08

### Fixed
- **MCP `read_timeout` float fix + surfacing `BaseExceptionGroup` root cause (RELEASE #196 / Issue #196):** two long-standing silent-failure traps in the live MemPalace MCP path. **D1 — float `read_timeout`:** `mcp==2.1.x` rejects a `datetime.timedelta` `read_timeout` (its own stub annotates `timedelta`, but the dispatcher does `float + timedelta` and raises `TypeError`). All three `ClientSession` call sites in `mempalace_memory_source.py` now pass `float(seconds)`, and the now-unused `timedelta` import is dropped from both `mempalace_memory_source.py` and `mempalace_persistent_session.py`. **D2 — surface `BaseExceptionGroup`:** the four swallow sites logged only the bare `type(e).__name__` (`"ExceptionGroup"`), which is exactly why the real `TypeError` hid for months. A new shared helper `summarize_exception_group()` (placed in `mempalace_persistent_session.py`, the leaf module, to avoid a new circular-import edge in the #191/#193 hot-spot pair) peels single-exception wrapper groups, extracts the first true root cause, reports its type + message, and attaches the deepest traceback frame (`file:line in func`); it is wired into all four sites. **D3 — test gate:** `tests/test_synthetic_natural_e2e.py` now asserts the live-MCP invariants (pytest-enforced) and `main()` asserts `fcount == 0`, so a pytest-collected run can no longer pass vacuously; live tests still `pytest.skip` under `PYTEST_CURRENT_TEST` (kill-switch) and run for real in script mode. Verified in an isolated non-`__editable__` venv (`mcp==2.1.1`, no `__editable__` finder, no egg-links, `memchorus 2.0.50`): script-mode E2E **10/10 passed** (the live reconnect path was exercised, with D2 surfacing `MCPError: … (origin: jsonrpc_dispatcher.py:444 in send_raw_request)` rather than a bare `ExceptionGroup`). Full suite **1917 passed / 10 skipped**, 0 failed, exit 0. Targeted MCP/exception-group suites **36/36** green. OPSEC clean (repo-identity author trailer; no operator paths / agent names / mail domains in the diff body or commit message). Bumps `__version__` 2.0.49 → 2.0.50 (next free patch; master already held 2.0.49 via the #191 test gate).

## [2.0.49] - 2026-09-08

### Added
- **Test gate for the #191 circular-import fix (RELEASE #191 follow-up / PR #195, merge `92396cd`):** the #191 fix (PR #193) was real and merged, but the named regression test `tests/test_bootstrap_alias_routing.py` is **not** a discriminator for it — it asserts `MEMCHORUS_CONFIG` key-alias routing, which stays green on the pre-fix head too, so a future regression of the circular import would have passed CI silently. This release adds the missing genuine gate, `tests/test_issue_191_mempalace_bootstrap_constructs.py` (4 tests, each spawning an isolated fresh-subprocess child with `MEMCHORUS_AUTO_ENABLED=true` + `HERMES_HOME=<tmpdir>` so the bootstrap path runs from a cold interpreter — the only condition under which the #191 circular import manifests). Test 4 is the discriminator: it inspects the child's own stderr for the exact `partially initialized module … circular import` signature and asserts the count is 0. RED (pre-fix head `d5f919f` / 2.0.46): 1 failed / 3 passed, `CIRCULAR_LOG_LINES=3` with the exact signature. GREEN (post-fix head `92e90d7`): all 4 pass, `CIRCULAR_LOG_LINES=0`. Full suite **1917 passed / 10 skipped** in isolated non-editable installs; OPSEC clean. No runtime, API, or packaging behaviour changed — test-only addition. Bumps `__version__` 2.0.48 → 2.0.49.

## [2.0.48] - 2026-09-07

### Fixed
- **Docs test exclusion: `.pending-issues/` scratch dir no longer trips the phantom-palace-layout lock (RELEASE #192 / Issue #192):** `test_docs_phantom_palace_layout` scans human-facing markdown for stale references to a previously-removed palace layout and asserts they're gone. Issue-draft scratch notes under `.pending-issues/` legitimately quote the old layout while still being worked on, so they must be excludable from that lock without weakening it. The fix adds `.pending-issues` to the test's `_EXCLUDE_DIRS` path-component set **and** to `.gitignore`, leaving every real doc (README, docs/, tests/) still scanned. Exclusion is narrow and the `".pending-issues"` entry matches the test's own `part in _EXCLUDE_DIRS` logic exactly (empirically confirmed). RED→GREEN reproduced independently in isolated non-editable installs: pre-fix head `d5f919f` fails the scratch note, post-fix head `42e7825` passes with the guard still alive. Independent review **APPROVE** — OPSEC clean, two files, zero new ruff findings. Bumps `__version__` 2.0.47 → 2.0.48.

## [2.0.47] - 2026-09-07

### Fixed
- **Bootstrap circular-import fix (RELEASE #191 / Issue #191):** v2.0.46 silently regressed the `MEMCHORUS_CONFIG` `memory_dir` override — during `_bootstrap()`, `mempalace_memory_source` read `palace_path` as a package attribute while the package was only partly initialised, which re-entered the package `__getattr__('palace_path')` → `_trigger_lazy_bootstrap()` → `_bootstrap()` and re-imported the same module mid-import, raising `ImportError`. Bootstrap then fell back to a bare `MemoryOrchestrator`, dropping the configured `memory_dir`. The one-line fix binds the module directly with `import memchorus.palace_path as palace_path`, which loads the submodule straight into `sys.modules` and bypasses the package `__getattr__` re-entry. Single-file, +1/−1 on the import line. RED→GREEN independently reproduced in isolated non-editable installs: pre-fix head `d5f919f` shows the `#191` circular-import `ImportError` + inactive orchestrator; post-fix head `26c26b1` is clean with the orchestrator active. Independent review **APPROVE** — OPSEC clean, single commit. Bumps `__version__` 2.0.46 → 2.0.47.

## [2.0.46] - 2026-09-06

### Added
- **Read-source markers + degradation surfacing + recovery probe (RELEASE #184 / Issue #184):** MemChorus recall used to return results without stating *where* they came from, and a dead MemPalace connection silently degraded to local fallback with no visible signal. This release makes the read path self-describing and the fallback loud. **`mempalace_memory_source.py`:** new explicit source markers — `SOURCE_MCP_LIVE = "mcp-live"` (result came from a live MCP-backed MemPalace read) vs `SOURCE_LOCAL_FALLBACK = "local-fallback"` (MCP unreachable, served from local Hermes default files) — and `recall_kg()` now keeps **`None` (source unreachable)** distinct from **`[]` (present but empty)**, live-only, so a disconnected KG is never misread as an empty one. **`hooks.py`:** degraded-source detection on the live path renders a short provenance note into recall output. **`relevance_engine.py`:** recovery probe wired into the serve path reuses the existing reconnect helper. **`install_doctor.py`:** `memchorus-doctor --recall` surfaces the active read source and any degradation. 13 new tests in `tests/test_issue_184_read_source_markers.py`. Independent review **PASS** — OPSEC clean, zero new ruff findings. Full suite **1916 passed / 6 skipped** post-merge. Bumps `__version__` 2.0.45 → 2.0.46.

## [2.0.45] - 2026-09-06

### Added
- **Pre-commit OPSEC sweep gate (t_b5aa0970 / #188):** a two-layer working-tree leak gate that stops operator PII from ever reaching a GitHub PR. **`scripts/opsec_sweep.py`** (stdlib-only, cross-platform, no venv needed) scans tracked and untracked text files in the working tree. Two tiers: *hard* (operator-PII — `/home/<user>/`, `@gmail`, `bubo@`, `@bubo`; non-zero exit on any hit, fails CI) and *warn* (project-convention + fixture tokens like `~/.hermes` and profile-name inputs; reported but not failing). A minimal file+reason allowlist suppresses 5 known-legitimate hits (test fixtures that *prove* OPSEC, doc placeholders, the gate script's own self-referential docstrings). **`.github/workflows/ci.yml`** gains a new `opsec-sweep` job that runs the gate on every PR and push, failing the whole run on any hard leak. Closes the gap this card names: 17× operator-path strings in an untracked/new test file that a tracked-only `git grep` gate would have missed. Bumps `__version__` 2.0.44 → 2.0.45 (next free patch slot; no collision with in-flight siblings).

## [2.0.41] - 2026-09-06

### Fixed

- **v1.9.0 release-notes inconsistency (issue #183):** the `### Removed` entry under `## [1.9.0]` was worded as "feedback_loop module removed … fully extracted," which a reader comparing it to the current tree could (reasonably) read as a false claim — because the *separate*, live single-file `src/memchorus/feedback_loop.py` (the GH#101 rebuild that landed in v2.0.20) sits right there today, and is actively imported from `hooks.py`'s `on_pre_llm_call` path (`self._try_feedback_loop(...)`, `FeedbackLoopManager` — 13 passing live tests in `tests/test_feedback_loop.py`). The two are genuinely different code: the v1.9.0 entry referred only to the older 7-file `src/memchorus/feedback_loop/*` *package*, which *is* gone from the tree. The entry now says so explicitly (disambiguated in place, no history rewritten) so the claim is accurate as written.
- **Stale skip reasons in `tests/test_feedback_correction_injection.py`:** all six tests in that module carried the skip reason "feedback_loop module removed in v1.9 — correction injection replaced by behavioral_trigger," which contradicted the live tree on both counts — (a) the (re-landed) correction-injection path is not removed, and (b) it was never replaced by `behavioral_trigger`; it landed as `FeedbackLoopManager.process_feedback()` inside the v2.0.20 rebuild. Those tests were written against the old package's `memchorus.feedback_loop.integration.inject_feedback_corrections()` API and were never re-targeted after GH#101; the skip reasons now say exactly that (and point at the current module) instead of naming the wrong replacement.
- **Dead comment in `src/memchorus/auto_bootstrap.py`:** a leftover `# --- Step 6: removed feedback_loop auto-load (v1.9.0)` sat above the function's `return orchestrator` with no matching step 6 in the function body — a non-functional artifact, and the same class of stale v1.9.0 claim this entry disambiguates elsewhere. Removed.

Bumps `__version__` 2.0.38 → 2.0.41 (skipping 2.0.39/2.0.40, already reserved in-flight on branch `feat/recall-location-standard-channels` for IMPL #163 / #163.2 — keeping the release chain collision-free per the repo's version-reservation convention). Docs-only + one dead-comment removal otherwise — no behavior, API, or packaging surface changed.

## [2.0.38] - 2026-09-05

### Added
- **source_file provenance through the auto-storage write path + `memchorus-doctor --provenance-report` (closes #166):** the auto-storage write path now records a non-empty `source_file` provenance field end-to-end — `capture_outcome()` sets it on the payload (`auto_storage_engine.py`), `save()` in `mempalace_memory_source.py` extracts it (blank → `None` → deterministic hash-key fallback), and it is forwarded to the `mempalace_add_drawer` MCP call **only when truthy**, so MemPalace's declared/stored/validated `source_file` field receives a real locator for every new record. The mirror cache (`cache_dir/*.json`) carries the field, so it is auditable after the fact. New `memchorus-doctor --provenance-report` (`--json`) reads the local cache and reports total / with-provenance / missing entries with a coverage percentage and a sample of un-provenanced entries; exit codes follow the contract (all provenanced = 0, some missing = 1, no cache dir = 2). When coverage < 100%, the doctor **proposes a one-time backfill policy** for the pre-#166 orphan set — Option A leave `source_file` empty (no recoverable source) vs Option B mark with an `orphan` sentinel — explicitly as a proposal; doctor remains read-only/diagnostic and **does not apply** any backfill, and the set is framed as a one-time migration (once applied, it no longer grows). Regression locks: `tests/test_mempalace_robustness_fixes.py` (end-to-end propagation, fallback-only-when-no-source, human-render policy text present/absent) and `tests/test_auto_storage_engine.py`, incl. a `TestProvenanceHumanRender` suite. Independent review PASS — both prior request-changes gates (backfill-policy text + neutral `/tmp/...` test fixture) resolved; full suite 1793 passed / 12 skipped (1 pre-existing local-env version-skew failure, reproduces on master base, not a regression); CI 5/5 (Linux+Windows 3.11/3.12 + integration). Bumps `__version__` 2.0.37 → 2.0.38 (next free dual-digit patch; no collision with sibling releases, keeping the release chain collision-free).

## [2.0.37] - 2026-09-05

### Added
- **Canonical palace-location release (closes #172):** the single shared resolver `memchorus/palace_path.py` (`palace_data_dir` / `palace_data_file` / `classify` / `migrate`) is now the ONE code path that decides where `chroma.sqlite3` lives. The MCP reader (`mempalace_memory_source` space form + equals form), the `auto_init` writer (`generate_config` now delegates `data_dir` to `palace_data_dir` instead of hardcoding `DEFAULT_DATA_DIR/profile`), and the new `memchorus-doctor --palace-layout` (`--strict`) subcommand all route through it, so writer / reader / doctor **structurally agree** on one path rather than coinciding on two independent constants. `memchorus-init --migrate <root>` is wired into `auto_init.cli_main` and dispatches to `palace_path.migrate()`, making the doctor's own durable-fix hint a runnable command. `palace_data_dir` now returns the caller's value **as-given** (str in → str out; `Path` in → `Path` out — runtime-identical for `Path` inputs) so the writer records the directory verbatim and no normalization can invent a subpath or rewrite separators. `_normalize_palace_args` is now a thin compat shim that emits exactly one WARNING on the legacy-leaf migration path. New regression locks: `tests/test_palace_canonical_by_construction.py` (writer / reader agree by construction, no rewrite, no WARNING), `tests/test_palace_path_alignment.py` (legacy sibling-leaf repoint + E2E reader-sees-writer), and `tests/test_palace_layout_doctor.py` (strict FAIL → `--migrate` → strict PASS), plus `tests/test_docs_phantom_palace_layout.py` (a grep lock that fails if the previously phantom per-profile palace layout reappears in human-facing docs). README per-profile section + `docs/REQUIREMENTS.md` layout row name the canonical leaf `profiles/<name>/.mempalace/palace/` and show `memchorus-doctor --palace-layout` as the verify command.

### Fixed
- **Windows cross-platform regression in `palace_data_dir` (closes #172 CI):** the no-descent branch previously ran `Path(root)` and returned the normalized `Path`, which on Windows rewrote a forward-slash path (`/opt/mem palace/data` → `\opt\mem palace\data`) and broke the pre-existing `tests/test_auto_init.py::test_data_dir_embedded_when_supplied` verbatim-identity assertion (Linux hides the bug because its native separator is `/`). The no-descent branch now returns the input as-given — a `str` stays a `str` — while the leaf branch still returns a real `Path` (a directory discovered on disk), and the one arithmetic consumer (`palace_data_file`) wraps in `Path(...)` so `/ CHROMA_FILE` always resolves. Windows 3.11 + 3.12 CI green.

### Changed
- Bumps `__version__` 2.0.36 → 2.0.37 (next free dual-digit patch; no collision with sibling PR #179 / #166, keeping the release chain collision-free).

## [2.0.36] - 2026-09-05

### Added
- **Multi-hop KG subgraph recall as a distinct channel (closes #167):** `knowledge_graph.build_subgraph(entity, hops, limit, relations)` walks a bounded 0–2 hop subgraph of the MemPalace knowledge graph (cycle-safe BFS, per-hop and total-limit caps, hops clamped `max(0, min(hops, 2))`). `orchestrator.recall_kg()` is a **separate** recall channel — not folded into the vector rank — with every entry stamped `channel="kg"` and `None` (unreachable) kept distinct from `[]` (empty). The new `memchorus-recall kg <entity> --hops N [--limit N] [--relations ...] [--json]` CLI prints entities, relations, edge weights (confidence), and source memories, or a clean exit-1 diagnostic on the unreachable path. KG recall hits are recorded through the same `HitRateTracker.record_recallhit` API as the vector path, so the auto-tuning loop (mark_relevant_injected_as_useful/_stale) receives KG data. The existing `kg_query(entity)` single-entity interface is **unchanged** (backward-compat locked by 3 dedicated tests). 29 new tests in `tests/test_kg_traversal.py` (backward-compat, subGraph bounds, channel-distinctness, CLI, hit-rate, dedup/cycle-safety, integration). Phase 2 write-side entity-extraction is **out of scope** and tracked as a separate issue (no `auto_save`/`update_drawer`/`on_ingest` in this diff). Independent review PASS — full suite 1775 passed / 12 skipped / 0 failed; KG sub-suite 29 tests in 2.4 s. Bumps `__version__` 2.0.35 → 2.0.36 (next free dual-digit patch; 2.0.33 is reserved by in-flight #172, keeping the release chain collision-free).

## [2.0.35] - 2026-09-05

### Added
- **Recall-quality BATTERY with pinned numeric floors (closes #168):** MemChorus previously had no *deterministic* recall@k / MRR / precision measurement — the existing `tests/test_recall_quality.py` asserted relative ordering (query-echoing scratch fixtures outrank/deprioritize correctly) but never measured *how well* recall actually ranked a committed corpus. This release adds a committed fixture corpus (`tests/data/recall_fixture_corpus.json`) and a battery (`tests/test_recall_battery.py`, 8 tests) that scores it with pure lexical + cosine features (no LLM) and hard-gates four metrics against pinned floors — `recall@5 ≥ 0.80` (measured 0.958), `recall@10 ≥ 0.85` (measured 0.958), `MRR ≥ 0.75` (measured 1.000), `precision@5 ≥ 0.25` (measured 0.383) — plus dedup, non-empty source-file scoping, and a determinism check that consecutive runs are byte-identical. A >5% drop below floor is a hard `pytest.Failed` (not a log); 0–5% is a `RecallRegressionWarning`. The battery is marked `recall_battery` and **opt-in** via `pytest --recall-battery` — the 1743-test fast path deselects it so CI matrix stays quick, and a dedicated CI battery step runs it on Linux 3.11/3.12, Windows 3.11/3.12, and the integration job. Runs in ~1.9 s. Independent review PASS — pre-existing `tests/test_recall_quality.py` (469 lines) untouched; full suite 1743 passed / 15 skipped, no regression. Bumps `__version__` 2.0.34 → 2.0.35 (next free dual-digit patch; 2.0.33 is reserved by in-flight #172, keeping the release chain collision-free).

## [2.0.34] - 2026-09-05

### Added
- **Recall explainability for `memchorus-doctor` (closes #173):** `memchorus-doctor --recall "<query>"` runs — read-only — the live recall pipeline and reports, per query, what would actually be injected: the full ranked list with per-component score contribution and rank position, the kept/dropped budget split (how many candidates were cut by the character cap and why), and the cross-turn suppression state (currently suppressed + remaining TTL). New `--limit N` bounds the list; `--json` emits a stable, exact-key-set schema for CI consumers. Injected-block shape is byte-identical when the show-dropped env var is unset (lock-verified). Structured DEBUG log lines (`recall.render`, `recall.dropped_by_budget`, `recall.suppressed`) give operators a trace without changing visible output. Exit codes: 0 (pipeline ran, even empty), 1 (no orchestrator or search error, with diagnostics), 2 (bad arguments). The scoring refactor is arithmetic-equivalent to pre-diff — no policy or threshold change. Independent review PASS; full suite 1745 passed, 13 skipped, no regression.

### Changed
- Bumps `__version__` 2.0.32 → 2.0.34 (skipping 2.0.33, already reserved by in-flight #172, keeping the release chain collision-free).

## [2.0.32] - 2026-09-04

### Added
- **OTel runtime declared as a core dependency (closes #169):** the former build definitions declared only `pydantic` + `pyyaml`, yet the MemPalace/MCP path imports the OpenTelemetry runtime at module load. Reinstalling `memchorus[mcp]` from GitHub into a shared venv let `pip` re-resolve the OTel family independently and split it (observed `opentelemetry-api 1.39.1` vs `opentelemetry-sdk 1.44.0`), which bricked `import memchorus` / `import mempalace` and tripped `pip check`. The OTel runtime is now a declared **core** dependency in the single canonical root `pyproject.toml` (post-#170): `opentelemetry-api/-sdk/-exporter-otlp-proto-grpc` pinned `>=1.2.0,<2.0` and `opentelemetry-instrumentation >=0.41b0,<1.0`, plus `packaging>=21.0` declared for the doctor gate. The floors match the installed `mempalace → chromadb 1.5.9` floors exactly, so a co-install resolves to one coherent line and never downgrades a shared venv already carrying OTel 1.44.0.

### Fixed
- **`memchorus-doctor --deps-check` regression gate (closes #169):** `memchorus-doctor` gains a `--deps-check` command that evaluates the *installed* OTel family against the declared set using `packaging.SpecifierSet`. It exits 1 (with a fix hint) on an `api`/`sdk`/`semantic-conventions` version split, warns when OTel is absent (the core still runs without it), and `--json` emits a CI-consumable `{ok, results}` payload. `docs/ARCHITECTURE.md`, `docs/REQUIREMENTS.md`, and `docs/SPEC.md` flip the former "Known packaging gap (OPEN)" note to "fixed in #169", citing the declared pin and the doctor gate. Regression-locked by `tests/test_install_doctor_deps_check.py` (asserts the coherent PASS path and a forced `api 1.44.0` / `sdk 1.39.1` split FAIL path). Independent review PASS in fresh venvs (t_480e6b1d) — reinstall-from-GitHub left the installed 1.44.0 OTel line unmoved, `pip check` clean post-coinstall, full suite 1732 passed / 12 skipped. Bumps `__version__` 2.0.31 → 2.0.32 (one patch above the v2.0.31 canonical-build release, keeping the release chain collision-free with #170).

## [2.0.31] - 2026-09-04

### Fixed
- **Single canonical build definition (closes #170):** MemChorus previously carried TWO divergent build definitions for the same package — the full packaging metadata in `setup.py` and a redundant `src/pyproject.toml` (no deps, no scripts, hard-coded version) that shadowed it. It now has exactly ONE: a root `pyproject.toml` (PEP 621 `[project]` table, PEP 517 setuptools backend) is the sole source of packaging truth. It carries name, description, readme, Python constraint, runtime deps (`pydantic`, `pyyaml`), the `mcp`/`dev` extras, the three console scripts (`memchorus-init`, `memchorus-doctor`, `memchorus-recalibrate`), and the `hermes_agent.plugins` entry point (`memchorus = memchorus.hooks`). The version is `dynamic`, derived from `src/memchorus/__init__.py::__version__` at build time, eliminating the second, separately-maintained packaging version string that could drift from the runtime one (the class of bug tracked in #118/#148). `setup.py` is reduced to a bare `setup()` shim (kept only for legacy `python setup.py` tooling; no packaging fields) and the shadowing `src/pyproject.toml` is removed. `scripts/check_version_sync.py` is updated to accept the new dynamic/shim layout while still failing on a stale concrete version in `setup.py`/`pyproject.toml`, a missing version in a real config, or a README/runtime value that disagrees with `__init__.py`. New `tests/test_build_def_convergence.py` (4 tests) locks the anti-drift invariant — one canonical build def, no divergent packaging versions, the gate passing, and the installed package's recorded version equaling both the runtime and source `__version__`. Bumps `__version__` 2.0.30 → 2.0.31 (one patch above the v2.0.30 docs-promotion release, so no two RELEASE cards in this batch collide on a number).

### Verified
- Independent review (t_2fd7a90e) in fresh venvs, not taken on the implementer's word: `pip install .[mcp]` and `uv pip install .[mcp]` each yield all 3 console scripts, the `hermes_agent.plugins` entry, an identical 5-dep set (pydantic, pyyaml, mcp, + dev), and `memchorus 2.0.30` with `pip check` clean; MemPalace co-install is conflict-free and both packages import in one interpreter. Version-sync gate PASS 4/4 (canonical `__init__` + README concrete-equal, `setup.py` equal-shim, pyproject dynamic), exit 0. Full suite: 1720 passed / 12 skipped (no regression). OPSEC clean — only the `memchorus@nous.systems` project email and the `BuboTheWise` GitHub owner appear in the diff and commit message; no agent names, local usernames, hostnames, or tokens.

## [2.0.30] - 2026-09-04

### Added
- **Public documentation set (promoted from the internal design docs):** the core engineering documents — `docs/REQUIREMENTS.md`, `docs/SPEC.md`, `docs/ARCHITECTURE.md`, `docs/lifecycle-analysis.md`, and `docs/hook-registration-audit.md` — are now published in the repo, with a new `## Documentation` index section in the README pointing readers to them. These were previously internal-only; this release makes the forward-looking requirements, spec, and architecture readable by contributors and third-party integrators (a prerequisite for active upstream support of the MemPalace project they build on).
- **OPSEC scrub:** every promoted document was reviewed for and stripped of identifying details before publication — hostnames, local usernames, profile/agent names, and internal task IDs were replaced with neutral placeholders (`<user>`, `<profile-a/b/c>`, `maintainer`). Public second-check: issue #165.

### Verified
- Re-scanned all five promoted documents after scrubbing: zero residual username / hostname / profile-name / internal-task-ID tokens (only the public `BuboTheWise` GitHub org appears, in install URLs and bylines, as intended). Bumps `__version__` 2.0.29 → 2.0.30 (one patch above the v2.0.29 HitRateTracker release that shipped to master in the meanwhile).

## [2.0.29] - 2026-09-04

### Fixed
- **Per-profile HitRateTracker (closes #171):** `HitRateTracker` is now a registry keyed by normalized memory directory instead of a single process-global singleton, so multi-profile in-process use no longer cross-pollinates hit-rate state or pins the first-resolved profile's tracker forever. `get_instance()` re-resolves the directory from the current `HERMES_PROFILE` on every call; `reset()` gained per-directory granularity. Full suite: 1716 passed, 12 skipped, 0 failures. Bumps `__version__` 2.0.28 → 2.0.29.

## [2.0.28] - 2026-09-01

### Fixed
- **Recall-quality fixes for scratch/fixture noise and the quiet palace re-point (closes #160, #161, #162):** three coupled recall-behaviour fixes, locked by nine new tests across three files.
  - **#160 — scratch/fixture demotion:** `orchestrator.search()`'s `_is_auto_metadata()` now carries a fourth detection path (PATH 4) so dict payloads that signal *scratch/fixture/example/test/demo* provenance — whether via a case-insensitive `categories` list or a `provenance` field — are demoted at the existing 0.3× auto-artifact weight, the same treatment already applied to auto-tool output (the `hermes_default` category/key-prefix paths and the `PENALTY_FACTOR` are unchanged). This stops a query-echoing scratch fixture from crowding a real standing-fact document out of the top-3 of the same search. Locked by `tests/test_scratch_fixture_demotion.py` (4 tests).
  - **#161 — standing-facts regression lock:** `tests/test_standing_facts_recorder.py` (2 tests) asserts a standing-facts document reaches the top-3 for its canonical query *and* outranks a query-echoing scratch fixture — the promotion-side complement to #160 (no non-test source changed for #161).
  - **#162 — loud palace-path rewrite:** `mempalace_memory_source._normalize_palace_args()` now emits a `WARNING` rather than a quiet INFO line when it re-points the reader at the populated leaf directory that actually holds `chroma.sqlite3` — a silent empty vault is now visible as a warning; the external contract (return shape) is unchanged. Locked by `tests/test_palace_loud_signal.py` (3 tests).
- Full suite: **1713 passed, 12 skipped, 0 failures.** Bumps `__version__` 2.0.27 → 2.0.28.

## [2.0.27] - 2026-09-01

### Fixed
- **Reader/writer DB-location alignment** (closes MemChorus #158; upstream MemPalace #2404, P1 open): `mempalace_memory_source.py` adds `_normalize_palace_args` + `_chroma_is_empty` — if a profile's `config.yaml` passes `--palace` pointing at the *parent* `.mempalace/` dir while the real data sits in `.mempalace/palace/`, the transport re-points at the leaf dir *only* when the leaf holds a non-empty `chroma.sqlite3` and the parent is empty/absent. All other cases (no flag, already-correct leaf, fresh install) are pinned no-op by the E2E test suite (`test_palace_path_alignment.py`), so the guard stays correct after upstream MemPalace ships their own fix for #2404.
- **README (closes MemChorus #159):** "Migrating an existing installation" subsection documents the per-profile `profiles/<name>/.mempalace/palace/` layout, the `--palace` contract, and the one-time migration steps for pre-split installs.
- **Docs (v2.0.27 contract note):** `mempalace_memory_source.py` known-layout note + per-profile path example corrected.

### Verified
- Reinstalled from GitHub (`pip install 'memchorus[mcp] @ git+https://github.com/BuboTheWise/MemChorus.git#master'` → v2.0.27); `__version__ = "2.0.27"`; fix functions present in site-packages.
- Per-profile `mempalace status`: expected drawer counts present (seed corpus shared across profiles, per-profile accumulation on new writes).
- Live MCP recall: 100% self-hit on own recent topics.
- `mempalace status` on a fresh/default profile: "No palace found" (vacuous, correct).


## [2.0.26] - 2026-08-31

### Added
- **Test-isolation guard (locks the v2.0.25 rule):** `tests/test_global_platform_guard.py` — a static AST scan that runs in the normal `pytest tests/` invocation and fails the suite if any test writes the global `os.name` / `sys.platform` (direct assignment, `setattr(os, "name")`, `monkeypatch.setattr(os, "name")`, `patch.object(os, "name")`, `patch("os.name")`, or the `sys.platform` analogues). Platform emulation must use a module-scoped fixture that hands the module under test its own `os` view — the exact pattern in `test_hermes_home.py`. Six self-tests prove the detector catches every bad form and leaves the sanctioned pattern / reads / `os.environ` mutations alone, so the guard cannot pass vacuously.

## [2.0.25] - 2026-08-30

### Fixed
- **Windows CI test-isolation (closes #147):** `test_hermes_home.py` posix-tier tests no longer patch the global `os.name` (which flipped `pathlib.Path` dispatch to `PosixPath` on Windows hosts and killed both `test-windows` jobs with a pytest `INTERNALERROR`). posix cases now route through a module-scoped `posix` fixture — the mirror of the existing `windows` fixture. 23/23 green.

## [2.0.15] - 2026-08-28

### Fixed
- **MemPalace source robustness (closes #136, #139, #143):** three latent reliability gaps in the live MemPalace path are now fixed. **#136** — `_McpClient.add_drawer()` only keyword-matched the response text, so a server reply of `{"success": false, ...}` with no error word (e.g. `{"success": false, "drawer_id": "d1"}`) read as a phantom success and corrupted the local mirror; it now reads the MemPalace MCP server's structured `{"success": bool}` flag first (and `{"error": ...}` context on failure) and falls back to keyword scanning only when the `success` field is absent. **#139** — `MemPalaceMemorySource` now enforces a `MIN_RECALL_SCORE` floor (default 0.5, overridable via `config['min_recall_score']`) on MCP search hits: `similarity` is higher=better (cosine distance mapped to similarity), so the lower-bound threshold keeps strong hits and drops weak/off-topic ones, mirroring the `HermesMemorySource` / `SessionSearchMemorySource` contract; entries without a reported similarity are kept. **#143** — `hooks._format_context_block()` now unwraps structured content payloads (`{"text": ...}`, nested `{"content": ...}`) into clean strings via a new `_unwrap_content_field()` helper (with a `json.dumps` fallback for arbitrary mappings/lists), instead of leaking `{'key': ...}` dict reprs into the injected context block. New `tests/test_mempalace_robustness_fixes.py` regression suite (28 tests) locks in structured-success detection, the recall floor (default/override/boundary/non-numeric), and content unwrapping (helper direct + end-to-end through the formatter). Bumps `__version__` 2.0.14 → 2.0.15.

## [2.0.14] - 2026-08-28

### Fixed
- **Hot-path DEBUG emit gated (closes #137):** `MistakeDetector.scan_user_text` no longer builds a formatted `logger.debug` record on every scan; the emit is now under `if logger.isEnabledFor(logging.DEBUG)`. The `TestPerformance::test_scan_time_within_budget` budget was widened from 2000µs to 5000µs with the module logger raised to WARNING for the measurement window, restoring a stable deterministic perf signal on CI. Bumps `__version__` 2.0.13 → 2.0.14.

## [2.0.13] - 2026-08-26

### Fixed
- **`[mcp]` extra pinned `<2.0` while Hermes base already ships `mcp 2.0.0` (closes #135):** `setup.py` declared `mcp>=1.0,<2.0`, forcing pip to downgrade any shared venv (e.g. the live Hermes runtime) to MCP 1.29.x the moment `memchorus[mcp]` was installed, silently moving the pin out from under the rest of the agent stack. MemChorus only imports `StdioServerParameters`, `stdio_client` and `ClientSession` — all three symbols are present in both the 1.29.x and 2.0.x API lines — so the `<2.0` upper pin was a precaution that had no runtime basis and created a direct conflict with hermes-agent's `mcp==2.0.0`. The range is now `>=1.29,<3.0`, letting both pins coexist in one environment. Verified by installing `memchorus[mcp]` from a venv already at `mcp 2.0.0`: the venv keeps `mcp 2.0.0`, all six MemChorus modules import cleanly, and the MCP transport symbols remain present. No code change — dependency-range and docs only. Bumps `__version__` 2.0.12 → 2.0.13.

## [2.0.12] - 2026-08-26

### Fixed
- **`EvictionEngine.structural_cleanup` reported N cleanups while deleting nothing (closes #126):** `lifecycle_eviction.py` accepted a `purge_fn` callback but never invoked it, and the loop `continue`d on falsy drawer keys — the exact keys that represent drained, purge-eligible drawers — so the returned count accumulated against drawers that were actually left untouched. Empty (falsy) drawer keys are now purged through `purge_fn(source, drawer_key)`; the return count reflects only successful (truthy) purges; every attempt is audit-logged with a `purged=True/False` field. `purge_fn=None` degrades gracefully (attempt logged, 0 counted). Both `purge_fn` and `audit_log` are now `Optional[...] = None` so existing call sites that pass required values are unaffected. Added `TestEvictionStructuralCleanup` regression suite covering purge-fn invocation per empty key with count parity, non-empty drawers left un-purged and uncounted, `purge_fn=None` returning 0 without raising, and failed purges not being counted. Bumps `__version__` 2.0.11 → 2.0.12.

## [2.0.11] - 2026-08-26

### Fixed
- **Orientation cache invalidation reached only one branch (closes #125):** in `orientation.py`, the per-key project identity for the `_CacheRegistry` key was computed separately in the cache-read path and the cache-write path, so a key written under the resolved project could be looked up under the raw caller value and vice-versa. `clear_orientation_cache()` / `clear_project()` therefore silently left entries on the other branch of the key, keeping stale results serving after a cache clear. The project value is now resolved once and used identically for both the lookup and the insert. Added `TestClearProjectBothKeyShapes` regression suite proving a clear issued against either key shape purges entries registered under the other, and that a subsequent search re-runs (cache miss) rather than returning the cleared entry. Bumps `__version__` 2.0.10 → 2.0.11.

## [2.0.10] - 2026-08-25

### Fixed
- **Stale README test-suite counts (closes #128):** the Testing section claimed '90+ test modules with 1378 collected tests'. Corrected to the measured live collection: `101 test files with 1,585 collected tests` (verified against `pytest --co` on this branch). Docs-only; no code or behavior change. Bumps `__version__` 2.0.09 → 2.0.10 (the task's planned 2.0.06 had already been consumed by the UTC-timestamps fix).

## [2.0.09] - 2026-08-25

### Fixed
- **Relevance recency crash on naive ISO-8601 timestamps (closes #123):** `RelevanceScorer._score_recency` in `relevance_engine.py` compared offset-naive parsed datetimes against a timezone-aware "now", raising `TypeError` (and corrupting recall scores) whenever a memory timestamp carried no UTC offset. Naive parsed values are now normalised to UTC before the delta computation, matching the established pattern in `lifecycle_retention.py`. Added `TestScoreRecencyNaiveIsoTimestamps` regression suite: naive timestamps produce bounded float scores, naive and aware scoring agree to 6 decimal places, and `None`/unparseable input degrades to the neutral 0.5 floor.

## [2.0.08] - 2026-08-25

### Fixed
- **guard-001 regex alternation typo (closes #130):** the `tool_call_check` pattern in the `guard-001-no-editable-install` prohibition rule had a second regex alternative of `\-\\s*e` (escaped dash followed by a literal backslash before `\\s`). Because the alternative is anchored after `\\s+`, it could never match a real invocation — the first alternative `-e` was the only one that actually matched. Normalised to `-\\s*e`. Added `test_guard001_tool_call_check_matches_editable_install_spacings` to lock in `.search()` success on both `pip install -e ./hermes-agent` and `pip install  -e  ./hermes-agent`. No rule id/severity/condition/block_action/rationale changes.

## [2.0.07] - 2026-08-25

### Fixed
- **MergeEngine docstring defaults (closes #127):** the `lifecycle_merge.MergeEngine` class docstring documented `similarity_min 0.3` and `duplicate_cluster_max 5`, but the constructor actually uses `0.75` and `3`. The docstring was corrected to match the code; no behavior change.

## [2.0.06] - 2026-08-24

### Fixed
- **Producer UTC-aware timestamps (closes #124):** the `proactive_check` / `proactive_save` stamping sites in `hermes_memory_source.py` and `session_search_memory_source.py` used naive `datetime.datetime.now()` (no timezone), producing ambiguous ISO timestamps whose ordering and meaning were machine-local. All 7 sites now emit `datetime.now(tz=datetime.timezone.utc)`, so proactive timestamps carry explicit `+00:00` offsets and sort correctly across timezones.

## [2.0.05] - 2026-08-24

### Fixed
- **Auto-init plugin enablement toggle:** `memchorus-init --enable-plugin` used `action=store_true` with `default=True`, so the CLI branch was never actually disabled. Replaced with a `--disable-plugin` toggle (off by default) so plugin enablement is genuinely toggleable. Closes #129.
- **Stale entry-point group reference:** a comment in `hooks.py` cited the plugin discovery group as `hermes.plugins.lifecycle`; corrected to the real group `hermes_agent.plugins` (as declared in `setup.py`). Closes #133.
- **README CLI docs:** updated the `memchorus-init` example and option table to document the renamed `--disable-plugin` flag.

## [Unreleased — 2.0.1-pre] - 2026-08-21

### Fixed
- **McpTransportDetector Shape B config parsing:** Hermes 3.x config files split MCP server definitions into separate `command` and `args` keys instead of a single shell-style command string. The transport detector previously ignored the `args:` key, causing MemPalace subprocesses to launch without `-m mempalace.mcp_server` arguments (silently falling back to local cache). Parser now correctly detects both legacy Shape A (single-string) and Hermes-native Shape B (split dict) formats. Backwards compatible — no breaking changes.
- **Test suite count corrected:** README references updated from 1388 to 1378 to match current live collection output (minor reduction due to environment-sensitivity shifts in two conditional MCP integration tests).

### Added
- **`_McpTransportDetector` unit test suite** (7 tests): Dual-shape config validation, missing args fallback, dead-path handling, and cache behavior coverage.

## [2.0.0] - 2026-08-19

### Fixed
- **OPSEC sanitization:** Complete sweep of public-facing repo — scrubbed internal agent names from examples, sanitized PKG-INFO build artifact, expanded .gitignore to exclude internal Hermes/Kanban workflow directories and scratch artifacts. Removed hardcoded local paths throughout README CalibrationEngine section. Test fixture `[executor]` replaced with `test_executor` to avoid PyYAML quoting collision.
- **Category validation:** Strict enforcement of known enum categories (`LEARNING`, `MISTAKE`, `DECISION`, `RESULT`). Stale test fixtures using deprecated `AUTO` string cleaned to match runtime guards. Tests that relied on `AUTO` as a real category tag updated.
- **Integration hook tests skip in CI:** `_hermes_plugins_list()` subprocess call now gracefully caught when the Hermes CLI is unavailable (GitHub Actions runners), preventing hard failures and allowing clean skips instead.
- **Duplicate @staticmethod decorator:** Removed redundant second `@staticmethod` on `_try_save_to` in orchestrator, fixing silent warning under Python 3.12+.

### Added
- **Install Doctor CLI diagnostic:** New `memchorus-doctor` command (`python -m memchorus.install_doctor`) runs 8 health checks: Python version (>=3.11), dependency integrity (pydantic/PyYAML), memory source registration, plugin hook state, config validation, auto-tune pipeline components (HitRateTracker/MistakeDetector/CalibrationEngine/AdaptiveThreshold), data directory readability/writability, and test suite discoverability. Returns exit code 0 on healthy install, non-zero on failures. Includes 25 unit tests.
- **GAP008 LRU cache eviction tests:** Unearthed and committed pre-existing test coverage verifying `OrderedDict` based LRU eviction in `_retrieve_cache`.
- **Test suite growth:** Test count increased from ~798 to 1378 across 90+ test modules, covering the full pipeline including parallel execution resilience.

### Removed
- **Stale feedback_loop references:** README post-audit section cleaned — removed reference to `feedback_loop/integration.py` which was already deleted in v1.9.0.

## [1.9.0] - 2026-08-14

### Added
- **Recall-time relevance boosting via CalibrationEngine:** `boost_factor_for_key()` computes per-key boosts from HitRateTracker history (frequency bonus + signal quality ratio). `RelevanceScorer.weighted_score()` applies multiplicative boost to recall results, producing 3x scores for high-value keys vs. baseline. New `MIN_OBSERVATIONS=3` sentinel prevents boosting on insufficient data.
- **Workflow compliance feedback loop verification:** Added verification tests ensuring behavioral enforcement hooks fire correctly across decision points and lifecycle events.

### Changed
- **OPSEC hardening:** Removed all hardcoded personal paths, PII, and sensitive identifiers from source code and documentation. Paths normalized to `~/.hermes/` or `$HOME` equivalents throughout. License header compliance fixed.
- **Storage resilience for ChromaDB compactor failures:** Vector store operations now tolerate ChromaDB internal state errors (compaction failures, checkpoint corruption) with graceful fallback instead of cascading crashes.

### Fixed
- **CI xdist singleton isolation:** Replaced fragile `sys.modules` mocking in `test_full_pipeline_integration` with direct singleton `_index` population wrapped in try/finally — eliminates cross-test pollution under parallel execution, restores all 16 tests green.

### Removed
- **Legacy `feedback_loop` package (the 7-file `src/memchorus/feedback_loop/*` directory) removed:** the v1.8-era package module was deprecated and fully extracted; its behavior is now enforced inline through the enforcement hooks and `behavioral_trigger`. This entry referred to that *package* specifically — it is **not** the same thing as the separate single-file `src/memchorus/feedback_loop.py` rebuild that landed shortly after (GH#101 / PR #112, shipped in v2.0.20), which is still live in the current tree and is a different code path entirely.

## [1.8.0] - 2026-08-13

### Added
- **Auto-tuning framework (HitRateTracker + MistakeDetector + AdaptiveThreshold + CalibrationEngine):** Full pipeline from recall outcome data → hit-rate tracking → mistake detection → adaptive threshold adjustment → YAML write-back. Includes `graceful_degradation` for unregistered profiles returning default confidence thresholds.
- **Memory benchmark module** with quantifiable metrics for recall accuracy and precision measurements.

### Changed
- **MemPalace subprocess optimization:** stderr noise suppression via filter wrapper, reducing console clutter during background operations.

## [1.7.0] - 2026-08-12

### Added
- **Testing documentation:** New `docs/TESTING.md` covering the full multi-layer test strategy — unit, integration, E2E MCP tests, benchmark metrics methodology and failure-mode testing approach (self-contained for third-party agents).
- **Improvement cycle documentation:** New `docs/IMPROVEMENT-CYCLE.md` describing the data-driven feedback loop from benchmark measurement through Kanban task-based fixes to post-merge verification and evolution reporting.
- **README testing section upgrade:** Added current test count (1260+ across 75 modules), benchmark infrastructure references, iterative improvement cycle cross-reference and MemPalace attribution link.

### Changed
- **Version bump to v1.7.0** (minor — new documentation capabilities reflecting the functional milestone reached).
- **MemPalace attribution clarified:** README now prominently links to [MemPalace GitHub](https://github.com/MemPalace/mempalace) as primary enhancement backend with explicit graceful-degradation explanation.

## [1.6.0] - 2026-08-06

### Changed
**Consolidation release.** Source version aligned with `__init__.py` = 2.0.0.
- **Documentation alignment:** Restored optional dependencies table and Pydantic/MCP version compatibility notes lost during merge conflict resolution. README version now matches `__init__.py` (2.0.0).

## [1.5.12] - 2026-07-29

### Fixed
- **GAP040:** `orchestrator.search()` now normalizes list/tuple query inputs to strings, preventing silent failures when batch queries are passed.
- **GAP018:** `SweepScheduler` properly wired to `LifecycleManager` on orchestrator initialization — lifecycle sweeps actually run instead of being silently skipped.
- Fixed callable-check bug in `orchestrator.py` that caused false negatives with certain property descriptors.

## [1.5.11] - 2026-07-29

### Added
- **Per-profile isolation:** Four-layer config cascade (global → profile → workspace → runtime) and instance registry with `get_orchestrator()` API for deterministic multi-session use.
- **on_session_end lifecycle hook + atexit safety net:** Prevents data loss if a session ends without explicit save. Save-call counter added for observability.

### Fixed
- **GAP045:** Fixed `TypeError: object of type 'int' has no len()` in `on_session_end` when pending items was a bare integer.
- **Recall injection key mismatch:** DecisionPoint.CONTEXTUAL_SYNTHESIS_COMPLETION added to _QUERY_MAP, fixing silent drops during behavioral trigger evaluation.
- **GAP044:** Removed `enforce()` calls and recall-context mutation from read paths (`retrieve`, `retrieve_with_source`, `search`) — reads no longer have side-effects. Cleaned stale `_recall_context`/`_has_enabled` references. Expanded enforcement hook test coverage.
- **GAP023:** Added missing MemorySource ABC facade methods to orchestrator.
- **GAP021:** `max_results` alias added to `search()` + `retrieve_with_source` provenance API for parameter consistency.

### Performance
- **GAP-053:** MCP subprocess now spawned lazily on first data-plane access instead of at import time, reducing cold-start overhead.

## [1.5.10] - 2026-07-29

### Added
- **RecursionGuard unified depth counter:** Replaced fragile boolean recursion sentinels (`_in_enforcement_save` / `_in_enforcement_recall` flags) in orchestrator.py with a single `RecursionGuard` depth counter using proper nesting semantics via context manager pattern. Currently active on `save()` enforcement hooks only — read paths (`retrieve`, `retrieve_with_source`, `search`) had enforcement removed by GAP044. The `auto_recall_engine.py` retains its own module-level `_REC_GUARD` boolean + instance-level `_in_enforcement_recall` guard for internal recursion blocking during `on_decision_point()`. Thread-safe under Python GIL via internal RLock. 26 deep-nesting tests added covering save → enforce → hook → save chains at 1–3 levels with full exception path coverage.

### Fixed
- **GAP026-C batched flush:** ToolCaptureBuffer caps saves, preventing excessive individual writes per session (50+ saved actions).
- **GAP015 fix:** DecisionPoint.CONTEXTUAL_SYNTHESIS_COMPLETION added to `_QUERY_MAP` in `auto_recall_engine.py`, fixing silent drops when behavioral triggers fire at contextual synthesis decision points.

## [1.5.09] - 2026-07-11

### Fixed
- **Hooks feedback integration:** `on_pre_llm_call` wired to both memory recall AND feedback loop evaluation. Before fix, feedback corrections were silently bypassed despite full implementation.
- **Consolidation safety guard:** `consolidate_key()` now prevents total data loss when all source retrievals fail during dedup — if no preferred target survives, all copies are preserved with a warning log instead of being deleted.
- **Critical orchestrator fixes:** Four bugs in routing logic, eviction behavior, and consistency guarantees resolved.

### Added
- MCP transport autodetect — reads `mcp_servers.mempalace.command` from config.yaml so users can override hardcoded module paths.
- Feedback loop auto-load at bootstrap with LoadSummary diagnostics for load-time visibility.
- RelevanceScorer zero-score bug fix — dict/list content no longer loses semantic query overlap.
- Lifecycle management layer (opt-in, `lifecycle.enabled: false` default) — LifecycleManager, SweepScheduler, AuditLogger with per-profile retention.

## [1.5.08] - 2026-07-10

### Added
- **Multi-Wing Routing:** Category-aware wing/room selection via `mempalace_routing` YAML config.
