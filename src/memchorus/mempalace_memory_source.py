"""MemPalace Memory Source Adapter - v2.1

Provides real integration with the MemPalace knowledge graph and diary system
via MCP stdio transport using the ``mcp`` Python SDK (v1.x).

Fallback behaviour: when MCP is unreachable the source degrades to a local
file cache so the orchestrator never loses its enhancement voice.
"""

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import asyncio

from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import yaml

from memchorus.memory_source import MemorySource
from memchorus.hermes_home import hermes_home, active_profile_name
import memchorus.palace_path as palace_path
from memchorus.mempalace_persistent_session import summarize_exception_group
import memchorus.wing_isolation as wing_isolation

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Issue #221 — distinguish a cold/absent key from a present-but-empty body.
# ---------------------------------------------------------------------------
class _RetrieveMiss:
    """Sentinel: the key is not present in the local cache at all.

    A source may legitimately store an *empty* body (``""`` or ``{}``) — that is
    a real value, not an absence.  A bare ``None`` cannot tell them apart, which
    made the low-signal-gate pointer ``read it: retrieve(key='…')`` dangle
    silently (stale pointer, no diagnostic, no way to know whether the key is
    cold or never existed).  A single well-known sentinel makes the miss
    distinguishable via ``is`` / ``isinstance`` for callers that need to tell
    the two apart (the read-contract test in #221, and the orchestrator's
    cold-cache fold-back at the API boundary).
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - diagnostic aid only
        return "<MemChorus retrieve MISS: key not found in local cache>"


RETRIEVE_MISS = _RetrieveMiss()

# --- Pointer-key / drawer-key form mapping (GH-329 / #330) ---------------------
# A pointer key (``learning-<sha16>`` / ``decision-<sha16>`` / ``mistake-<sha16>``)
# is a *MemChorus flat-file* ID: category tag + ``sha256[:16]``.  The same logical
# entry is written to the local JSON cache under its *drawer-store* form
# (category uppercased, tag/dash → ``_``): ``DECISION_<sha16>``.  The injected
# ``memchorus-recall retrieve <key>`` directive carries the *flat* form, so a
# read that probed only the flat filename 404'd against the drawer-form cache file
# (and vice-versa) — the "structural 404" diagnosed in GH-329.  Probing both
# forms on read makes either form resolve.
#
#   flat   decision-88e86e5790c4c3ec   (category tag, dash,  sha256[:16])
#   drawer DECISION_88e86e5790c4c3ec   (category tag, underscore, same sha)
_POINTER_KEY_RE = re.compile(
    r"^(?P<cat>[A-Za-z][A-Za-z0-9]*)(?P<sep>[-_])(?P<hex>[0-9a-fA-F]{8,})$"
)


def _cache_key_variants(key: str) -> List[str]:
    """Candidate cache-file basenames for ``key``, in priority order.

    For a pointer key (``<tag>-<hex>`` / ``<tag>_<hex>``) this yields the key
    itself plus its cross-form twin: the flat form (``decision-<hex>``) and the
    drawer-store form (``DECISION_<hex>``), so a read of either resolves the
    cache file written under the other.  Non-pointer keys (no ``<tag>[-_]
    <8+hex>`` shape — e.g. ``k1`` or a full ``drawer_<wing>_<room>_<sha>`` id)
    yield ``[key]`` only, so existing round-trip and real-drawer_id reads see
    no change.
    """
    variants = [key]
    m = _POINTER_KEY_RE.match(key)
    if m:
        drawer_form = f"{m.group('cat').upper()}_{m.group('hex')}"
        if drawer_form not in variants:
            variants.append(drawer_form)
        flat_form = f"{m.group('cat').lower()}-{m.group('hex')}"
        if flat_form not in variants:
            variants.append(flat_form)
    return variants


# --- Wing / room routing defaults (§1 + §3 of spec) ----------------------------
_DEFAULT_WING_MAP: Dict[str, str] = {
    "DECISION": "memchorus_decisions",
    "LEARNING": "memchorus_learning",
    "MISTAKE": "memchorus_learning",  # mistakes group with lessons
    "RESULT": "memchorus_general",
    # IMPL #209 (a1): per-project working-state snapshots.  The shared
    # "memchorus_workspace" wing groups all project working-state drawers
    # together (design memo §2, Q3 — shared wing + project meta field).
    "WORKING_STATE": "memchorus_workspace",
    "DEFAULT": "memchorus_general",  # catch-all fallback inside the map
}

_DEFAULT_ROOM_MAP: Dict[str, str] = {
    "DECISION": "decisions",
    "LEARNING": "lessons-learned",
    "MISTAKE": "corrections",
    "RESULT": "outcomes",
    # IMPL #209 (a1): aligned with corpus_balancer.WORKING_STATE_ROOMS.
    "WORKING_STATE": "working-state",
    "DEFAULT": "general",
}

# #360 — process-level latch for the wing-collection sync warnings (one
# warning per process, not one per failed save).
_WING_SYNC_STATE: Dict[str, bool] = {"warned": False}


def _wing_sync_state() -> Dict[str, bool]:
    """Accessor for the once-per-process warning latch in ``_sync_wing_collection``."""
    return _WING_SYNC_STATE


def _run_async(coro):
    """Execute an async coroutine in a fresh event loop.

    Uses ``asyncio.run()`` which is the safe, modern way to execute a coroutine
    from synchronous code.  On rare occasions (e.g. inside a test harness that
    already drives its own event loop) calling ``asyncio.run()`` raises
    ``RuntimeError('set_event_loop_policy')``.  We catch that fall‑back to the old
    manual loop pattern while logging a warning so operators know an unusual
    environment is in play.

    Also catches ``BaseExceptionGroup`` (raised by anyio TaskGroups when the MCP
    subprocess dies mid-operation) and returns ``None`` gracefully instead of
    crashing the event loop.
    """
    try:
        return asyncio.run(coro)
    except BaseExceptionGroup as exc:
        # anyio TaskGroup teardown propagates ExceptionGroup / BaseExceptionGroup
        # (which inherit from BaseException, NOT Exception).
        # Return None so callers treat this as a normal failure rather than
        # crashing the entire event loop.
        logger.warning(
            "_run_async: caught %s (%d sub-exc(s)): %s — returning None",
            type(exc).__name__,
            len(exc.exceptions),
            exc,
        )
        return None
    except RuntimeError as exc:
        if "set_event_loop" in str(exc):
            # Already inside running event-loop — fall back to manual loop.
            # The coroutine *will* run, but callers should prefer passing back an
            # awaitable instead of mixing sync/async boundaries here.
            logger.warning(
                "_run_async: already-in-loop; falling back to new_event_loop: %s",
                exc,
            )
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(coro)
            finally:
                loop.close()
        raise  # re-raise unexpected RuntimeErrors (e.g. "no running event loop")


def _chroma_is_empty(path: Path) -> bool:
    """Return True if the given chroma.sqlite3 has no useful data.

    Thin delegate to :func:`memchorus.palace_path.is_chroma_empty` — the
    single source of truth for "is this an empty shell" shared by the
    writer, reader, and doctor.  Kept as a private alias so existing
    internal call sites (and the historical name) keep working; semantics
    are byte-identical to the pre-refactor inlined version.
    """
    return palace_path.is_chroma_empty(path)


def _normalize_palace_args(args: list[str]) -> list[str]:
    """Re-point ``--palace <path>`` at the canonical leaf that holds the
    real data when the configured path is one level too shallow.

    MemPalace's reader opens ``os.path.join(palace_path, "chroma.sqlite3")``
    verbatim (``mempalace/mcp_server.py``) — it never descends into a
    sub-directory.  When a profile's ``--palace`` accidentally points at
    the *parent* dir (``.mempalace``) while the real data is in
    ``.mempalace/palace/chroma.sqlite3``, the reader opens an empty shell
    at the parent level and the corpus is invisible (status/search/KG all
    report 0).

    **This is now a thin compat shim over :mod:`memchorus.palace_path`.**
    The parent-vs-leaf decision lives entirely in
    :func:`memchorus.palace_path.palace_data_dir` so the writer
    (``auto_init``) and the reader cannot disagree.  The historical
    return contract and the operator WARNING are preserved exactly —
    this is locked by :mod:`tests.test_palace_path_alignment` and
    :mod:`tests.test_palace_loud_signal`, so the message string and the
    list shape must stay byte-identical.

    Rules (idempotent, single-level descent, no path invention):

    - No ``--palace`` flag → return args unchanged.
    - ``--palace <P>`` resolves to a different dir than ``P``
      (i.e. ``P`` is the empty-shell parent and ``P/palace`` holds the
      data) → rewrite to that dir.
    - ``P`` already holds the data (correct leaf), or it is a fresh
      install with no chroma anywhere → no-op.
    - Also handles ``--palace=<P>`` (equals form).

    Returns a new list; the input list is not mutated.
    """
    result = list(args)  # copy, never mutate caller's list

    def _rewrite(idx: int, value: str) -> None:
        """Rewrite position ``idx`` in result to ``value`` (with loud log)."""
        old = result[idx]
        result[idx] = value
        logger.warning(
            "Rewrote --palace %s -> %s; parent dir was an empty shell. "
            "If this repeats on your side, point at the leaf palace/ dir "
            "directly or ask the MemPalace maintainers to fix the "
            "default-path mismatch.",
            old,
            value,
        )

    for i, tok in enumerate(result):
        # Space form:  --palace <PATH>
        if tok == "--palace" and i + 1 < len(result):
            parent = Path(result[i + 1])
            resolved = palace_path.palace_data_dir(parent)
            if resolved != parent:
                _rewrite(i + 1, str(resolved))
            break

        # Equals form: --palace=<PATH>
        if tok.startswith("--palace="):
            parent = Path(tok[len("--palace=") :])
            resolved = palace_path.palace_data_dir(parent)
            if resolved != parent:
                _rewrite(i, f"--palace={resolved}")
            break

    return result


class _McpTransportDetector:
    """Detect MCP transport configuration from Hermes config.yaml.

    Reads ``$HERMES_HOME/config.yaml`` (or ``~/.hermes/config.yaml``) and looks
    for the key path ``mcp_servers.mempalace.command``.  When present the value
    is split with ``shlex.split()`` into a command + args list suitable for
    subprocess launch.

    Returns a dict like::

        {"command": "/path/to/python",
         "args": ["-m", "mempalace.mcp_server"],
         "resolved_from": "config.yaml mcp_servers.mempalace.command"}

    or ``None`` when no override is configured, allowing the caller to fall
    through to the existing discovery chain.

    **Caching (v2.3):** Results are cached at module level for 60 seconds to
    avoid redundant config.yaml parsing, PATH lookups, and warning spam when
    multiple ``MemoryOrchestrator`` instances are created in the same process.
    The cache can be cleared manually via ``_McpTransportDetector.clear_cache()``
    if the user changes config between runs.
    """

    # Module-level cache: (result_dict_or_None, timestamp) with 60s TTL.
    _DETECTION_CACHE: tuple[Optional[Dict[str, Any]], float] = (None, 0.0)
    _CACHE_TTL: float = 60.0
    # Tracks the resolved target path that the cached result was computed for,
    # so repeated calls with a *different* config_path still trigger a fresh scan.
    _CACHED_TARGET: Optional[str] = None
    # Track whether the "no transport found" warning has already been emitted
    # so we don't spam the user across multiple orchestrator instances.
    _WARNING_EMITTED: bool = False

    @staticmethod
    def _find_config() -> Optional[Path]:
        """Locate the Hermes config.yaml file."""
        env_home = os.environ.get("HERMES_HOME", None)
        candidates: List[Path] = []

        if env_home and env_home != "~/.hermes":
            candidates.append(Path(env_home) / "config.yaml")

        home_config = hermes_home() / "config.yaml"
        if home_config not in candidates:
            candidates.append(home_config)

        for c in candidates:
            if c.is_file():
                return c
        return None

    @staticmethod
    def _fallback_to_path() -> Optional[Dict[str, Any]]:
        """Fall back to shutil.which('mempalace-mcp') on PATH when config parsing fails."""
        binary = None
        try:
            from shutil import which

            binary = which("mempalace-mcp")
        except Exception:
            pass

        if binary:
            return {
                "command": binary,
                "args": [],
                "resolved_from": f"PATH (shutil.which) -> {binary}",
            }
        return None

    @staticmethod
    def _log_config_guidance() -> None:
        """Log actionable guidance when no MCP transport is found."""
        if _McpTransportDetector._WARNING_EMITTED:
            return  # suppress repeated warnings across orchestrator instances
        _McpTransportDetector._WARNING_EMITTED = True
        yaml_snippet = (
            "\n  mcp_servers:\n"
            "    mempalace:\n"
            "      command: /path/to/mempalace-mcp\n"
            "\nTo enable it, add this to your config.yaml.\n"
            "Alternatively, install the MCP transport via pip:\n"
            "  pip install memchorus[mcp]"
        )
        logger.warning(
            "_McpTransportDetector: no MCP transport found. Configure MemPalace in config.yaml:\n%s",
            yaml_snippet,
        )

    @staticmethod
    def clear_cache() -> None:
        """Clear the detection cache and warning flag.

        Call this if you change Hermes config.yaml between orchestrator runs
        or during tests.  Resets both the result cache and the one-shot
        warning guard so the next ``detect()`` re-runs the full scan.
        """
        _McpTransportDetector._DETECTION_CACHE = (None, 0.0)
        _McpTransportDetector._CACHED_TARGET = None
        _McpTransportDetector._WARNING_EMITTED = False

    @staticmethod
    def detect(config_path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
        """Parse config.yaml and return transport override, or None.

        Falls back to ``shutil.which('mempalace-mcp')`` when config is missing,
        invalid, or lacks the expected key path. Logs actionable guidance if
        nothing can be found at all.

        **Caching:** On the first call (or after TTL expiry) this runs the full
        detection chain.  The result and a timestamp are stored in
        ``_DETECTION_CACHE`` for ``_CACHE_TTL`` seconds (default 60 s).
        Subsequent calls within the window return the cached value without
        re-parsing config.yaml or spawning subprocesses.

        Parameters
        ----------
        config_path :
            Explicit path to the Hermes config file.  When omitted, auto-locates
            via ``_find_config()``.
        """
        now = time.monotonic()

        # Resolve the target path BEFORE checking the cache so we can compare
        # it with the previously cached target.  This way repeated calls with the
        # SAME config get a fast cached return, but calls that pass a different
        # config_path always trigger a fresh scan (fixes CI ordering issues).
        target = (
            config_path
            if config_path is not None
            else _McpTransportDetector._find_config()
        )
        target_key = str(target) if target is not None else "<auto-detect>"

        cached_result, cached_ts = _McpTransportDetector._DETECTION_CACHE
        if (now - cached_ts) < _McpTransportDetector._CACHE_TTL:
            if _McpTransportDetector._CACHED_TARGET == target_key:
                return cached_result

        # --- cache miss or expired — run full detection -------------------

        if target is None:
            logger.debug("_McpTransportDetector: no config.yaml found")

        # Try to parse config — on any failure, fall through to PATH fallback
        goto_fallback = target is None  # type: bool
        data = None  # typed so Pyright knows it's never unbound
        parts: list[str] = []

        if not goto_fallback:  # target is not None here
            try:
                with open(target) as f:  # ok – target proven Path above
                    data = yaml.safe_load(f)
            except Exception as exc:
                logger.warning(
                    "_McpTransportDetector: failed to parse %s: %s", target, exc
                )
                goto_fallback = True

        if not goto_fallback:
            if not isinstance(data, dict):
                logger.warning("_McpTransportDetector: config.yaml is not a mapping")
                goto_fallback = True

        # Navigate mcp_servers -> mempalace -> command (only when data is valid).
        mcp_servers: dict = {}
        mempalace_cfg: dict = {}
        command_raw: str | None = None

        if not goto_fallback:
            mcp_servers = data.get("mcp_servers", {})  # type: ignore[union-attr]
            if not isinstance(mcp_servers, dict):
                goto_fallback = True

        if not goto_fallback:
            mempalace_cfg = mcp_servers.get("mempalace", {})
            if not isinstance(mempalace_cfg, dict):
                goto_fallback = True

        # Support two config shapes:
        #  Shape A (legacy): command is a single shell string to split via shlex.
        #  Shape B (Hermes native): command is an executable path, args is a list.
        cfg_args: Optional[List[str]] = None

        if not goto_fallback:
            cfg_args = mempalace_cfg.get("args", None)
            if cfg_args is not None and not isinstance(cfg_args, (list)):
                # args key exists but isn't a list — treat as invalid shape
                logger.warning(
                    "_McpTransportDetector: config 'args' is not a list (%s) — skipping override",
                    type(cfg_args).__name__,
                )
                cfg_args = None

            command_raw = mempalace_cfg.get("command", None)
            if not command_raw or not isinstance(command_raw, str):
                goto_fallback = True

        parts: list[str] = []
        if not goto_fallback and cfg_args is not None:
            # Shape B: command is a path, args is already split.
            assert isinstance(command_raw, str)  # narrowed above
            parts.append(command_raw)
            parts.extend(cfg_args)
        elif not goto_fallback:
            # Shape A (legacy): split the command string into argv parts.
            assert isinstance(command_raw, str)  # narrowed above
            try:
                if os.name != "nt":
                    # POSIX: shlex handles quoting and shell-style escaping.
                    parts = shlex.split(command_raw)
                else:
                    # Windows paths use backslashes, which POSIX shlex would
                    # treat as escape characters and swallow (GH-146 Windows CI).
                    # Split on unquoted whitespace and unquote each token:
                    # "C:\x\python.exe" -m foo -> ['C:\\x\\python.exe', '-m', 'foo']
                    parts = []
                    for token in command_raw.strip().split():
                        if (
                            len(token) >= 2
                            and token[0] in "'\""
                            and token[-1] == token[0]
                        ):
                            token = token[1:-1]
                        parts.append(token)
            except ValueError as exc:
                logger.warning(
                    "_McpTransportDetector: invalid command string in config.yaml: %s",
                    exc,
                )
                goto_fallback = True

        if not goto_fallback and not parts:
            goto_fallback = True

        # Uniform expansion pass (both shapes, command + every arg).
        if not goto_fallback and parts:
            try:
                from memchorus.state_inventory import expand_portable_path
            except Exception:
                expand_portable_path = os.path.expanduser
            parts = [expand_portable_path(x) for x in parts]

        # Validate the resolved command actually exists on disk before trusting
        # the config override. If it doesn't, fall through to PATH discovery so
        # we don't return a dead path that crashes subprocess launch.
        if not goto_fallback:
            cmd_path = Path(parts[0])
            if not (cmd_path.exists() and os.access(cmd_path, os.X_OK)):
                logger.warning(
                    "_McpTransportDetector: config override points to non-existent or "
                    "non-executable file: %s — falling back to PATH discovery",
                    parts[0],
                )
                goto_fallback = True

        # If we found a valid override, normalize the --palace path so the
        # reader sees the same layout the writer writes.  See
        # _normalize_palace_args for the rules (single-level descent to a
        # leaf dir that actually holds chroma.sqlite3; no path invention).
        if not goto_fallback and len(parts) > 1:
            parts[1:] = _normalize_palace_args(parts[1:])

        # If we found a valid override, return immediately.
        if not goto_fallback:
            resolved = {
                "command": parts[0],
                "args": parts[1:],
                "resolved_from": f"config.yaml mcp_servers.mempalace ({target})",
            }

            logger.info(
                "_McpTransportDetector: config override detected -> command=%r, args=%r, source=%s",
                resolved["command"],
                resolved["args"],
                resolved["resolved_from"],
            )

            _McpTransportDetector._DETECTION_CACHE = (resolved, now)
            _McpTransportDetector._CACHED_TARGET = target_key
            return resolved

        # Fallback: try PATH discovery
        fallback = _McpTransportDetector._fallback_to_path()
        if fallback:
            logger.info(
                "_McpTransportDetector: using PATH fallback -> %s", fallback["command"]
            )
            _McpTransportDetector._DETECTION_CACHE = (fallback, now)
            _McpTransportDetector._CACHED_TARGET = target_key
            return fallback

        # Nothing found — show actionable guidance before giving up
        _McpTransportDetector._log_config_guidance()
        _McpTransportDetector._DETECTION_CACHE = (None, now)
        _McpTransportDetector._CACHED_TARGET = target_key
        return None


async def _call_tool_async(
    command: str,
    args: list,
    timeout: float,
    name: str,
    arguments: dict,
) -> Any:
    """Async core of _McpClient._call wrapped in proper error handling.

    The entire async context-manager body (including teardown) is caught so
    that anyio ``BaseExceptionGroup`` — raised when internal TaskGroups
    cancel on timeout or process exit — cannot escape the sync wrapper
    and crash the orchestrator session.
    """
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.client.session import ClientSession

    server_params = StdioServerParameters(
        command=command,
        args=args,
    )

    texts: list[str] = []
    try:
        async with stdio_client(server_params) as (r_stream, w_stream):
            async with ClientSession(
                read_stream=r_stream,
                write_stream=w_stream,
                read_timeout_seconds=float(timeout),
            ) as session:
                await session.initialize()
                result = await session.call_tool(name, arguments=arguments)

                # Parse the MCP tool result into JSON dict (or raw text if unparsable).
                try:
                    if hasattr(result, "content") and result.content:
                        for block in result.content:
                            if hasattr(block, "type"):
                                if getattr(block, "type", "") == "text":
                                    texts.append(str(getattr(block, "text", "")))
                except Exception:
                    pass
    # Catch BaseException (excluding KeyboardInterrupt/SysExit) to handle
    # anyio's BaseExceptionGroup which does NOT inherit from Exception.
    except BaseExceptionGroup as exc:
        logger.warning(
            "_call_tool_async: caught BaseExceptionGroup (%d sub-exc(s)) — %s",
            len(exc.exceptions),
            summarize_exception_group(exc),
        )
        return {}

    raw = "\n".join(texts) if texts else ""
    try:
        return json.loads(raw) if raw else {}
    except (json.JSONDecodeError, TypeError):
        return {"raw": raw} if raw else {}


class _McpClient:
    """Minimal stdio client for MemPalace.

    Strategy (v2.1): open a **fresh subprocess + session per tool call**.
    This avoids the impossible lifecycle problem of keeping an async ClientSession
    alive inside a synchronous class while its internal reader/writer tasks
    would be dead once they leave their context manager.

    The cost is starting a Python subprocess for each operation, but MemChorus
    save/retrieve/search are not firehose operations -- the overhead is acceptable.

    **Transport resolution chain (v2.2):**
    0. ``config.yaml mcp_servers.mempalace.command`` — user override from Hermes config
       (highest priority, checked by ``_McpTransportDetector``)
    1. ``config.get("python_bin")`` — explicit user override passed to the constructor
    2. ``shutil.which("mempalace-python")`` — dedicated shim on PATH
    3. pipx venv locations (existing)
    4. ``sys.executable`` (existing)
    5. ``python3`` on PATH (existing)
    6. ``/usr/bin/python3`` fallback, lowest priority (existing)
    """

    def __init__(self, timeout: float = 30.0, config: Optional[Dict[str, Any]] = None):
        self.timeout = float(timeout)
        self._connected = False
        self._config = config or {}

        # Persistent session (avoids per-call subprocess death that crashes ChromaDB)
        self._persistent_session = None

        # Step 0: Check Hermes config.yaml for mcp_servers.mempalace.command override
        self._transport_override: Optional[Dict[str, Any]] = (
            _McpTransportDetector.detect()
        )

        if self._transport_override:
            logger.info(
                "MCP transport: using config.yaml override -> %s",
                self._transport_override.get("resolved_from"),
            )

        # Always discover python_bin as a fallback so _python_bin attribute exists.
        self._python_bin = self._discover_python()

    # Patterns in MemPalace stderr that are informational noise, not errors.
    _NOISE_PATTERNS = [
        "HNSW mtime gap",
        "MemPalace MCP Server starting",
        "Embedding function initialized",
        "stdin EOF -- client disconnected",
    ]

    @classmethod
    def _filter_command(
        cls, python: str, child_cmd: Optional[list] = None
    ) -> tuple[str, list]:
        """Return a command that runs MemPalace MCP server via a thin stderr filter.

        Spawns a tiny Python -c wrapper that starts mempalace.mcp_server and
        filters out repetitive informational noise from stderr while letting
        real errors / warnings pass through untouched.

        If ``child_cmd`` is None, defaults to [python, "-m", "mempalace.mcp_server"].
        Pass a custom list when a config override (Shape B) specifies different args/env.

        Lifetime (issue #239): the child runs in its own process group
        (``start_new_session=True``) and the wrapper installs a SIGTERM/SIGINT
        handler plus an ``atexit`` hook that reap that group (terminate ->
        wait up to 5s -> SIGKILL -> wait). Without this, a host SIGTERM on the
        wrapper orphans ``mcp_server`` and it accumulates, contending on
        ``chroma.sqlite3``. The stderr-filter behaviour is unchanged.
        """
        effective_cmd = (
            child_cmd if child_cmd else [python, "-m", "mempalace.mcp_server"]
        )
        # Build the filter script as plain string to avoid f-string escaping issues.
        filtered_patterns = [repr(p) for p in cls._NOISE_PATTERNS]
        patterns_str = ", ".join(filtered_patterns)
        script_lines = [
            "import subprocess, sys, os, signal, atexit;",
            "p = subprocess.Popen("
            + repr(effective_cmd)
            + ", stderr=subprocess.PIPE, start_new_session=True);",
            "_reaped = [False];",
            "def _reap():",
            "    if _reaped[0]:",
            "        return",
            "    _reaped[0] = True",
            "    if hasattr(os, 'killpg'):",
            "        try: os.killpg(p.pid, signal.SIGTERM)",
            "        except Exception:",
            "            try: p.terminate()",
            "            except Exception: pass",
            "    else:",
            "        try: p.terminate()",
            "        except Exception: pass",
            "    try: p.wait(timeout=5)",
            "    except Exception:",
            "        if hasattr(os, 'killpg'):",
            "            try: os.killpg(p.pid, signal.SIGKILL)",
            "            except Exception: pass",
            "        try: p.wait(timeout=2)",
            "        except Exception: pass",
            "signal.signal(signal.SIGTERM, lambda s, f: (_reap(), sys.exit(128 + int(s))));",
            "signal.signal(signal.SIGINT, lambda s, f: (_reap(), sys.exit(128 + int(s))));",
            "atexit.register(_reap);",
            "for line in p.stderr:",
            "  s = line.decode('utf-8','replace').strip();",
            f"  if not any(pat in s for pat in [{patterns_str}]):",
            "    print(s, file=sys.stderr);",
            "rc = p.wait(); sys.exit(rc)",
        ]
        wrapper = "\n".join(script_lines)
        return (python, ["-c", wrapper])

    # Patterns in stderr that indicate an ImportError inside the MCP child
    # (pydantic / pydantic_core failing on import) — surfaced verbatim by
    # :meth:`_probe_pydantic_import` and the MCP child's stderr passthrough,
    # and matched here so they are never swallowed as generic noise.
    _IMPORT_ERROR_PATTERNS = (
        "pydantic_core",
        "cross-abi",
        "pydantic",
        "importerror",
    )

    @classmethod
    def _probe_pydantic_import(
        cls, python: str, extra_path: Optional[str] = None, timeout: float = 15.0
    ) -> tuple[bool, str]:
        """Pre-flight check (issue #250): verify ``import pydantic`` works in the
        MCP subprocess's interpreter before any tool call is attempted.

        Runs ``python -c "import pydantic; import pydantic_core; print('ok')"``,
        inserting ``extra_path`` (if given) at the front of ``sys.path`` to
        reproduce the subprocess's import environment — e.g. to surface a
        *shadow* ``pydantic.py`` in a CWD or a *cross-ABI pydantic_core*
        mismatch that ``pip`` metadata would not reveal.

        Returns a two-element tuple:
          * ``ok=True,  msg="pydantic + pydantic_core import OK"`` — healthy
          * ``ok=False, msg=<raw stderr text>`` — the child exited non-zero;
            ``msg`` carries verbatim the ImportError (including any
            ``pydantic_core`` / cross-ABI detail).

        Callers (``connect()``) should log ``msg`` at WARNING or ERROR level
        and fall back gracefully rather than masking the real error.
        """
        code_parts = []
        if extra_path:
            # Insert at front of sys.path so a shadow module in ``extra_path``
            # is found before site-packages (mirrors how the MCP server would
            # import pydantic when CWD / PYTHONPATH resolves there).
            code_parts.append(f"import sys; sys.path.insert(0, {extra_path!r})")
        code_parts.append("import pydantic")
        # pydantic_core is the C extension that typically fails on cross-ABI
        # mismatches even when the pydantic pure-Python wrapper is importable.
        code_parts.append("import pydantic_core")
        code_parts.append("print('ok')")
        probe_code = "\n".join(code_parts)

        try:
            proc = subprocess.run(
                [python, "-c", probe_code],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return (False, f"pydantic pre-flight probe timed out (>{timeout:.0f}s) for {python!r}")
        except OSError as exc:
            return (False, f"pydantic pre-flight probe failed to exec {python!r}: {exc}")

        if proc.returncode == 0 and "ok" in (proc.stdout or ""):
            return (True, "pydantic + pydantic_core import OK")

        # Non-zero exit: carry the child's stderr verbatim — this is where
        # the cross-ABI / shadow detail lives.  Fall back to a structured
        # diagnostic if stderr was empty (e.g. a segfault with no output).
        stderr_text = (proc.stderr or "").strip()
        if not stderr_text:
            stderr_text = f"<child exited rc={proc.returncode} with no stderr output>"
        # Trim to a reasonable cap but keep the tail (the actual exception
        # text is what matters).
        if len(stderr_text) > 2000:
            stderr_text = "...\n" + stderr_text[-2000:]
        return (False, f"pydantic pre-flight failed: {stderr_text}")

    def _get_transport(self) -> tuple[str, list]:
        """Return (command, args) for launching the MCP subprocess.

        Priority 0: config.yaml override from ``_McpTransportDetector``.
        Fallback: filtered python command via :meth:`_filter_command` that suppresses
        informational noise while letting real errors through.

        IMPORTANT: All paths MUST go through the stderr filter wrapper, otherwise
        "MemPalace MCP Server starting" and "stdin EOF -- client disconnected" lines
        flood the user's terminal (issue discovered 2026-08-21).
        """
        if self._transport_override:
            cmd = self._transport_override["command"]
            args = list(self._transport_override["args"])
            effective_child = [cmd] + args
            return self._filter_command(self._python_bin, child_cmd=effective_child)
        return self._filter_command(self._python_bin)

    def _discover_python(self) -> str:
        """Discover a Python interpreter for the MCP subprocess.

        Discovery chain (highest to lowest priority):
        1. ``config.get("python_bin")`` -- explicit user override
        2. ``shutil.which("mempalace-python")`` -- dedicated shim on PATH
        3. pipx venv locations:
           - ``~/.local/share/pipx/venvs/mempalace/bin/python``
           - ``~/.local/pipx/venvs/mempalace/bin/python``
        4. ``sys.executable`` -- shares env with this process
        5. ``python3`` on PATH -- system-wide / conda environments
        6. ``/usr/bin/python3`` as absolute fallback

        Returns the first candidate confirmed to exist and be executable, plus logs
        a diagnostic explaining how the path was resolved.
        """
        # Step 1: explicit config override
        user_path = self._config.get("python_bin", None)
        if user_path:
            expanded = os.path.expanduser(user_path)
            real = os.path.realpath(expanded)
            if Path(real).exists():
                logger.info(
                    "python_bin resolved via explicit config override: %s", real
                )
                return real
            else:
                logger.warning(
                    "config.python_bin points to non-existent file: %s (expanded: %s) -- skipping",
                    user_path,
                    expanded,
                )

        # Step 2: sys.executable — the actively-running venv interpreter
        # (issue #250: this is "the one that started the gate"; must win
        # over stale PATH shims and pipx venv locations)
        py = sys.executable
        if Path(py).exists():
            logger.info("python_bin resolved via sys.executable (same env): %s", py)
            return py

        # Step 3: dedicated PATH shim
        mp_python = shutil.which("mempalace-python")
        if mp_python:
            logger.info(
                "python_bin resolved via PATH shim (mempalace-python): %s", mp_python
            )
            return mp_python

        # Step 4: pipx venv locations
        for pipx_candidate in [
            os.path.expanduser("~/.local/share/pipx/venvs/mempalace/bin/python"),
            os.path.expanduser("~/.local/pipx/venvs/mempalace/bin/python"),
        ]:
            if Path(pipx_candidate).is_file():
                logger.info("python_bin resolved via pipx venv: %s", pipx_candidate)
                return pipx_candidate

        # Step 5: python3 on PATH
        py3 = shutil.which("python3")
        if py3:
            logger.info("python_bin resolved via python3 on PATH: %s", py3)
            return py3

        # Step 6: absolute fallback
        abs_fallback = "/usr/bin/python3"
        if Path(abs_fallback).exists():
            logger.warning(
                "python_bin fell back to absolute path (no other candidates): %s",
                abs_fallback,
            )
            return abs_fallback

        # All paths exhausted -- sys.executable is our best guess (may not
        # exist on disk in some exotic setups, but we still return it so
        # subprocess.Popen raises a real OSError rather than a TypeError)
        logger.warning(
            "python_bin could not verify any candidate via Path.exists or shutil.which; "
            "falling back to sys.executable: %s",
            py,
        )
        return py

    def connect(self) -> bool:
        """Start server subprocess via persistent session (avoids per-call death).

        Returns True when a live, initialized persistent session is ready for tool calls.

        Falls back to the legacy one-shot probe model if persistent mode fails.
        """
        cmd, args = self._get_transport()
        if not Path(cmd).exists():
            logger.warning("MCP transport command does not exist: %s", cmd)
            return False

        is_override = bool(self._transport_override)
        if is_override:
            logger.info(
                "connect: using config.yaml override (command=%r, args=%r)",
                cmd,
                args,
            )

        # ---- Pre-flight: verify pydantic imports in the subprocess interpreter ----
        # (issue #250: a cross-ABI pydantic_core mismatch or a shadowed
        # pydantic.py makes "import pydantic" fail inside the child; surface
        # the real error now, before the first tool call eats it as a generic
        # MCP failure.)
        try:
            import_ok, import_diag = self._probe_pydantic_import(
                self._python_bin,
                extra_path=os.environ.get("PYTHONPATH") or None,
            )
            if import_ok:
                logger.debug("connect: pydantic pre-flight probe passed for %s", self._python_bin)
            else:
                import_diag_cleaned = import_diag
                if any(pat in import_diag_cleaned.lower() for pat in self._IMPORT_ERROR_PATTERNS):
                    logger.warning(
                        "connect: pydantic import pre-flight FAILED in %s — %s "
                        "(likely cross-ABI pydantic_core mismatch or shadowed pydantic "
                        "module; see 'install -m memchorus doctor --deps-check')",
                        self._python_bin,
                        import_diag_cleaned,
                    )
                else:
                    logger.warning(
                        "connect: pydantic import pre-flight failed in %s — %s",
                        self._python_bin,
                        import_diag_cleaned,
                    )
        except Exception as exc:  # probe must never block connection attempts
            logger.debug("connect: pydantic pre-flight probe raised (ignored): %s", exc)

        # ---- Persistent session mode: one subprocess stays alive across calls ----
        try:
            from memchorus.mempalace_persistent_session import PersistentMcpSession

            self._persistent_session = PersistentMcpSession(
                command=cmd, args=args, timeout=self.timeout
            )
            started = self._persistent_session.start()
            if started:
                logger.info(
                    "connect: persistent MCP session initialized (timeout=%ss)",
                    self.timeout,
                )
                self._connected = True
                return True
        except Exception as exc:
            logger.warning(
                "connect: persistent session failed (%s:%s) falling back to per-call model",
                type(exc).__name__,
                exc,
            )

        # ---- Legacy one-shot probe + per-call subprocess fallback ----
        # Skip entirely during test runs — stdio probes are flaky under CI infra where
        # the MemPalace binary is missing and just blocks on subprocess I/O forever.
        if "PYTEST_CURRENT_TEST" in os.environ:
            self._connected = False
            return False

        try:
            from mcp.client.stdio import StdioServerParameters, stdio_client
            from mcp.client.session import ClientSession
        except ImportError as exc:
            logger.warning(
                "connect: MCP SDK not installed (missing %s) — legacy probe skipped",
                exc,
            )
            self._connected = False
            return False
        server_params = StdioServerParameters(command=cmd, args=args)

        async def _do_init():
            async with stdio_client(server_params) as (r_stream, w_stream):
                async with ClientSession(
                    read_stream=r_stream,
                    write_stream=w_stream,
                    read_timeout_seconds=float(self.timeout),
                ) as session:
                    await session.initialize()
            return True

        try:
            result = _run_async(asyncio.wait_for(_do_init(), timeout=self.timeout))
            if result is not True:
                self._connected = False
                return False
            logger.info(
                "connect: legacy per-call probe succeeded (persistent unavailable)"
            )
            self._connected = True
            return True
        except BaseExceptionGroup as exc:
            logger.warning(
                "connect: MCP init failed with BaseExceptionGroup (%d sub-exc(s)) — %s",
                len(exc.exceptions),
                summarize_exception_group(exc),
            )
            self._connected = False
            return False
        except Exception as exc:
            logger.warning(
                "connect: legacy probe failed with %s: %s", type(exc).__name__, exc
            )
            self._connected = False
            return False

    # -- tool calling ---------------------------------------------------------------

    def _call(self, name: str, arguments: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Route through persistent session or fall back to per-call subprocess.

        When a live persistent session exists (its ``alive`` flag is True), the
        call goes through that session so ChromaDB gets a stable connection and
        can flush its WAL between operations.  If the persistent session dies
        mid-flight, we tear it down and fall back to the legacy one-shot model
        so the operation still completes.
        """
        # ---- Persistent session path ----
        if self._persistent_session is not None and self._persistent_session.alive:
            result = self._persistent_session.call_tool(name, arguments)
            if result is not None:
                return result
            logger.warning(
                "_call: persistent session died mid-flight — tearing down for reconnect"
            )
            try:
                self._persistent_session.stop()
            except Exception as exc:
                logger.warning("_call: stop persistent session failed: %s", exc)
            finally:
                self._persistent_session = None
                self._connected = False

        # ---- Legacy per-call subprocess fallback ----
        cmd, args = self._get_transport()
        if not Path(cmd).exists():
            return None

        try:
            result = _run_async(
                asyncio.wait_for(
                    _call_tool_async(cmd, args, self.timeout * 2, name, arguments),
                    timeout=self.timeout * 2,
                )
            )
            # Success path — clear dead-connection flag if previously set.
            if not self._connected:
                logger.info("MemPalace MCP connection re-established after failure.")
                try:
                    self._connected = self.connect()
                except Exception:
                    self._connected = False
            return result
        except BrokenPipeError as exc:
            logger.error("_call: broken pipe to MCP server: %s", exc)
            self._connected = False  # force re-connect on next call
            return None
        except asyncio.TimeoutError as exc:
            logger.error("_call: MCP call timed out: %s", exc)
            self._connected = False  # reset; may recover on next attempt
            return None
        except OSError as exc:
            logger.error(
                "_call: OS error communicating with MCP server (%s): %s",
                type(exc).__name__,
                exc,
            )
            self._connected = False
            return None
        except BaseExceptionGroup as exc:
            # anyio TaskGroup raises this when internal reader/flusher tasks
            # are cancelled or crash (does NOT inherit from Exception).
            logger.warning(
                "_call: MCP call raised BaseExceptionGroup (%d sub-exc(s)) — %s",
                len(exc.exceptions),
                summarize_exception_group(exc),
            )
            self._connected = False
            return None
        except ImportError as exc:
            # issue #250: pydantic / pydantic_core failing on import inside the
            # MCP child. Surface the FULL message verbatim — cross-ABI detail
            # and shadow-module tracebacks must reach the log, not a bare None.
            logger.error(
                "_call: MCP child hit ImportError (often a pydantic / pydantic_core "
                "cross-ABI mismatch or shadowed module): %s "
                "(run 'python -m memchorus doctor --deps-check' for detail)",
                exc,
            )
            self._connected = False
            return None
        except Exception as exc:
            # Catch-all: log anything else and degrade gracefully.
            logger.error(
                "_call: unexpected error during MCP call: %s (%s)",
                type(exc).__name__,
                exc,
            )
            self._connected = False
            return None

    def call_tool(
        self, name: str, arguments: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Call a MemPalace MCP tool.  Returns parsed dict or None."""
        if not self._connected:
            return None
        return self._call(name, arguments)

    # -- convenience wrappers -------------------------------------------------------

    @staticmethod
    def _unwrap_responses(data: Any) -> Any:
        """Unwrap MCP search envelope nesting.

        MemPalace server returns results wrapped in envelope dicts with a
        ``"results"`` key:  ``{"query": ..., "filters": ..., "results": [...]}``

        Also handles a list of such envelopes by extracting inner hit dicts.
        Passes through data that is already flat (no envelope detected).
        """
        if isinstance(data, dict) and "results" in data:
            inner = data["results"]
            return inner if isinstance(inner, list) else [inner]
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and "results" in item:
                    inner = item["results"]
                    if isinstance(inner, list):
                        return inner
        return data

    def search(
        self,
        query: str,
        limit: int = 5,
        *,
        wing: Optional[str] = None,
        room: Optional[str] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """mempalace_search -> list of dicts."""
        # mempalace's MCP server caps search/list ``limit`` at 100
        # (mcp_server._MAX_RESULTS); a larger value is rejected as
        # "Invalid params ... 'limit' must be at most 100", which tears down
        # the persistent MCP session and kills recall injection in-process.
        # Callers such as the lifecycle manager pass limit=10_000 / limit=500
        # to enumerate broadly — clamp here so *every* caller stays under the
        # server ceiling regardless of intent. (#315)
        try:
            limit = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            limit = 5
        args: Dict[str, Any] = {"query": query, "limit": limit}
        if wing is not None:
            args["wing"] = wing
        if room is not None:
            args["room"] = room
        result = self.call_tool("mempalace_search", args)
        if result is None:
            return None

        # Unwrap "result" / "results" envelope layers before anything else.
        if isinstance(result, dict):
            for candidate_key in ("result", "results"):
                if candidate_key in result:
                    result = result[candidate_key]
                    break

        data = self._unwrap_responses(result)

        if isinstance(data, str):
            try:
                data = json.loads(data)
            except (json.JSONDecodeError, TypeError):
                return [{"raw_text": data}]

        return (
            data
            if isinstance(data, list)
            else ([data] if isinstance(data, dict) else [])
        )

    # Textual rejection markers used when an MCP response carries no
    # structured ``success`` field. The word ``"wing"`` itself is deliberately
    # NOT in this list — a real wing name can contain it — but the rejection
    # phrases *"unknown wing" / "does not exist"* are. (#136)
    _DRAWER_ERR_WORDS = (
        "error",
        "failed",
        "failure",
        "not found",
        "no such",
        "does not exist",
        "unknown wing",
        "unknown room",
        "empty",
        "invalid",
        "missing",
        "rejected",
    )

    def _drawer_call_succeeded(self, result: Any) -> bool:
        """Interpret a ``mempalace_add_drawer`` response as success/failure.

        Prefers the structured ``success`` flag the MemPalace MCP server emits
        (``{"success": True, ...}`` / ``{"success": False, "error": ...}``) and
        only falls back to keyword scanning when that field is absent. (#136)
        """
        if isinstance(result, dict):
            if "success" in result:
                return bool(result.get("success"))
            text = str(
                result.get("result", result.get("error", ""))
                if result.get("result") is not None or result.get("error") is not None
                else result
            ).lower()
            return not any(word in text for word in self._DRAWER_ERR_WORDS)

        text = str(result).lower()
        return not any(word in text for word in self._DRAWER_ERR_WORDS)

    def add_drawer(
        self,
        wing: str,
        room: str,
        content: str,
        source_file: Optional[str] = None,
        project: Optional[str] = None,
    ) -> bool:
        """mempalace_add_drawer -> True only when the server accepted the write.

        ``source_file`` (optional, IMPL #166): provenance identifier forwarded
        to the MemPalace MCP server so the drawer's metadata carries
        non-empty provenance.  The MCP schema already declares this param;
        MemChorus simply never passed it before.

        ``project`` (optional, Active-Project-Detection A3): the active project
        slug the drawer was written under.  Forwarded to the server so the
        drawer's metadata carries a ``project`` mark — the primary binding
        signal for :func:`memchorus.relevance_engine.closet_bound_result`.
        Forwarded as-is; a backward-compat server that doesn't know the param
        still accepts the call (extra JSON-RPC params are ignored by the
        server's arg-parsing, per the MCP tool contract) — but see the
        A5 note in the design doc if you need a hard server-side guarantee.
        """
        args: Dict[str, Any] = {"wing": wing, "room": room, "content": content}
        if source_file:
            args["source_file"] = source_file
        if project:
            args["project"] = project

        # --- write-boundary scope warning (issue #286) --------------------
        # The add_drawer MCP tool forwards ``wing`` to the server verbatim, so
        # this client is the only in-process surface that can observe a foreign
        # write landing in a *named* profile's palace.  Classify the wing against
        # the active profile; if it is not in-namespace (cross-profile or a bare
        # project slug), log a warning so operators can see the leak at the
        # moment it happens.  Detection only — we never block the write.  On the
        # shared ``default`` profile this resolves to ``None`` and is silent.
        try:
            _active_profile = active_profile_name()
            _issue = wing_isolation.classify_wing(wing, active_profile=_active_profile)
            if _issue is not None:
                logger.warning(
                    "add_drawer boundary: wing '%s' is %s for profile '%s'%s — "
                    "writing anyway (detection only, issue #286). %s",
                    wing,
                    _issue.kind,
                    _active_profile,
                    f" (owned by {getattr(_issue, 'owner', None)})" if getattr(_issue, "owner", None) else "",
                    _issue.detail,
                )
        except Exception as exc:  # pragma: no cover - guard must never break the write
            logger.debug("add_drawer boundary check skipped: %s", exc)

        # --- write-time orphan enforcement (issue #305) -------------------
        # #286 catches *foreign* wings (a small number of misrouted rows).
        # #305 is the row-weighted problem: the write path sometimes stores
        # a timestamp / empty / case-variant / unrecognized slug as the wing,
        # and those rows are silently invisible to wing-scoped recall.  When
        # ``wing_isolation.enforce_on_write`` is enabled (default), coerce the
        # wing to its canonical in-namespace target before forwarding to the
        # server so *new* writes can no longer strand rows.  Detection-only
        # (log, write as-is) when disabled — the #286 behaviour above.
        try:
            import memchorus.wing_orphans as _orphans

            _prof = active_profile_name()
            _valid = _orphans.valid_wings_for_profile(_prof)
            _info = _orphans.classify_wing_value(wing, _valid)
            if _info is not None and _info.suggested_target:
                if _orphans.enforce_on_write_enabled(_prof):
                    logger.info(
                        "add_drawer boundary: coercing orphan wing %r (%s) "
                        "-> %r for profile %r (issue #305)",
                        wing, _info.category, _info.suggested_target, _prof,
                    )
                    args["wing"] = _info.suggested_target
                else:
                    logger.warning(
                        "add_drawer boundary: orphan wing %r (%s) for profile "
                        "%r — writing anyway (enforce_on_write=false, #305)",
                        wing, _info.category, _prof,
                    )
        except Exception as exc:  # pragma: no cover - guard must never break the write
            logger.debug("add_drawer orphan guard skipped: %s", exc)

        result = self.call_tool("mempalace_add_drawer", args)
        if result is None:
            return False

        return self._drawer_call_succeeded(result)

    def kg_query(self, entity: str) -> Optional[List[Dict[str, Any]]]:
        """mempalace_kg_query -> list of fact dicts."""
        result = self.call_tool("mempalace_kg_query", {"entity": entity})
        if result is None:
            return None

        data = self._extract_kg_result(result)
        if data is None:
            return []
        return self._coerce_facts(data, entity)

    def kg_subgraph(
        self,
        entity: str,
        hops: int = 1,
        limit: int = 10,
        relations: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Bounded multi-hop KG subgraph (IMPL #167).

        Returns the full subgraph dict produced by
        :func:`memchorus.knowledge_graph.build_subgraph`, or ``None`` when
        the MCP server is unreachable (seed-entity query returned ``None``).

        Multi-hop expansion is performed **client-side**.  The MemPalace MCP
        ``kg_query`` tool accepts only a single-entity name + optional
        ``direction``/``as_of`` — it has no ``hops`` or ``limit`` parameters.
        Traversing beyond the seed therefore requires fan-out: this method
        issues one ``self.kg_query(entity)`` per unique neighbour discovered
        during expansion.  Results are cached to avoid redundant MCP round-
        trips.  ``hops`` is clamped to [0, 2]; total relations are capped at
        ``limit`` (default 10).  When ``relations`` is non-empty, only facts
        whose ``predicate`` is in that list are kept.

        Distinction from "unreachable":
          * seed entity returned ``None`` from :meth:`kg_query` → ``None``
            (MCP down, source unusable)
          * seed entity returned ``[]`` → empty subgraph (connected, no data)
        """
        from .knowledge_graph import build_subgraph

        hops = max(0, min(int(hops), 2))
        limit = max(1, int(limit))

        # Per-entity cache so build_subgraph's repeated fetch_facts(entity)
        # calls do not re-issue the MCP request.
        cache: Dict[str, Optional[List[Dict[str, Any]]]] = {}
        # Mutable flag so the closure can report seed unreachability back.
        _seed_unreachable = [False]

        _fetch = self.kg_query  # bound method, stable reference

        def fetch_facts(e: str) -> List[Dict[str, Any]]:
            if e not in cache:
                result: Optional[List[Dict[str, Any]]] = _fetch(e)
                cache[e] = result
                if result is None and e == entity:
                    _seed_unreachable[0] = True
            stored = cache[e]
            return stored if stored is not None else []

        subgraph: Dict[str, Any] = build_subgraph(
            entity=entity,
            fetch_facts=fetch_facts,
            hops=hops,
            limit=limit,
            relations=relations,
        )

        if _seed_unreachable[0]:
            return None

        subgraph["_all_facts"] = cache.get(entity) or []
        return subgraph

    # -- KG helpers -----------------------------------------------------

    @staticmethod
    def _extract_kg_result(raw) -> Optional[Dict[str, Any]]:
        """Peel the outer ``{"result": ...}`` / JSON-string envelope layers.

        ``mempalace_kg_query`` returns its payload in this shape::

            {"result": {json-string of the real payload}}

        where the real payload looks like::

            {"entity": "...", "active_facts": [...], "facts": [...], "count": N}

        Returns the inner dict or ``None`` when nothing usable was found.
        """
        if raw is None:
            return None
        # Peel the outer envelope
        if isinstance(raw, dict) and "result" in raw:
            raw = raw["result"]
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    return None
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                return None
        if isinstance(raw, dict):
            return raw
        return None

    @staticmethod
    def _coerce_facts(inner: Any, entity: str) -> List[Dict[str, Any]]:
        """Return a flat fact list from an inner KG payload.

        The KG query response may return facts under any of these keys:
        ``active_facts``, ``facts``, or the whole payload may itself be
        a bare fact list.  Returns an empty list when nothing useful is found.
        """
        if inner is None:
            return []
        # Already a bare list of facts
        if isinstance(inner, list):
            return [f for f in inner if isinstance(f, dict)]
        if isinstance(inner, dict):
            for key in ("active_facts", "facts"):
                if isinstance(inner.get(key), list):
                    return [f for f in inner[key] if isinstance(f, dict)]
            # Fallback: the dict itself may be a single fact
            return [{**inner, "subject": entity}]
        return []

    def close(self):
        """Shut down the persistent session if one exists."""
        if self._persistent_session is not None:
            try:
                self._persistent_session.stop()
            except Exception as exc:
                logger.warning("_McpClient.close: stop failed: %s", exc)
            finally:
                self._persistent_session = None
                self._connected = False

    @property
    def is_alive(self) -> bool:
        """Return True when either persistent session or legacy probe is live."""
        if self._persistent_session is not None:
            return self._persistent_session.alive
        return self._connected


# --- Memory source implementation --------------------------------------------------------


class MemPalaceMemorySource(MemorySource):
    """Memory source backed by the live MemPalace MCP server with local fallback.

    When the MCP connection succeeds, save/retrieve/search route through real
    MemPalace tools (wing = ``memchorus``).  If the MCP server is unreachable at
    init time or crashes mid-flight, operations silently fall back to a local
    JSON cache directory so the orchestrator continues functioning.

    Configuration keys (passed via *config*):

    ``cache_dir``   Local fallback path (default ``~/.hermes/mempalace_cache``).
    ``mcp_timeout`` Seconds before an MCP call is considered failed (default 10).
    ``skip_mcp``    If true, skip live MCP connection entirely (local fallback only).
                   Useful for testing (default false).
    ``python_bin``  Override the auto-detected Python interpreter for the MCP subprocess.
                    Accepts an absolute path or a path relative to ``~``. When set the
                    discovery chain skips directly to verifying the candidate.
    ``mempalace_routing``  A dict with ``wing_map`` and/or ``room_map` sub-dicts
                          (§1 + §3 of spec).  Omitted → built-in defaults.
                           Empty dict → also built-in defaults (AC-R3.1).
    """

    # Built-in routing tables — used when config provides no override or is empty.
    _WING_MAP_DEFAULT = _DEFAULT_WING_MAP
    _ROOM_MAP_DEFAULT = _DEFAULT_ROOM_MAP

    # (#139) Recall-score floor. MemPalace reports ``similarity`` as a
    # [0, 1]-scale figure (cosine distance mapped to similarity, higher =
    # better) — so a *lower-bound* threshold keeps strong hits and drops the
    # weak/off-topic ones, mirroring the siblings' MIN_RECALL_SCORE default.
    MIN_RECALL_SCORE = 0.5

    # (#184) Read-path source markers — distinguish live-MemPalace hits from
    # hits served out of the local fallback cache so agents and operators can
    # tell which content is authoritative and which is a stale snapshot.
    # These values stamp the `source` field on recall hits (previously the
    # source-name "mempalace" for both paths, which made live vs. cached
    # content indistinguishable downstream).
    SOURCE_MCP_LIVE = "mcp-live"
    SOURCE_LOCAL_FALLBACK = "local-fallback"

    def _ensure_connected(self) -> bool:
        """Establish MCP connection if it hasn't been established yet.

        Lazy initialization — the subprocess is not spawned until this method
        is called for the first time.  Returns True when a live session exists,
        False when the probe fails (caller should fall back to local cache).

        Honors ``skip_mcp``: when True the connection attempt is skipped
        entirely and False is returned immediately.
        """
        # skip_mcp takes precedence — never try to connect when explicitly disabled.
        if self.config.get("skip_mcp", False):
            return False

        if self._connected and self._client.is_alive:
            return True

        try:
            self._connected = self._client.connect()
        except Exception:
            self._connected = False

        return self._connected

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        name: str = "mempalace",
    ):
        super().__init__(name=name, config=config)
        self._name = name
        self.config = config or {}

        # GH-297: the active Hermes profile name (injected by auto_bootstrap).
        # auto_init._build_wing_map() writes *profile-prefixed* wing_map keys
        # (e.g. ``cthugha_DECISION``); _resolve_wing() needs this to try the
        # prefixed form when the bare category misses.
        self._profile_name: str = str(self.config.get("profile_name") or "").strip()

        # --- Routing configuration (§1 + §3) ---------------------------------
        routing_cfg = self.config.get("mempalace_routing", None)
        if isinstance(routing_cfg, dict) and routing_cfg:
            self._routing_config = routing_cfg
        else:
            self._routing_config = {}

        # GH-325: ``routing.source`` is the required marker that makes a
        # routing section *active*.  A section without it is a silent no-op
        # fallback (writes succeed but land on wings unresolvable by
        # drawer/room queries).  Record it for introspection and warn when
        # a populated routing section is missing the marker.
        self.routing_source: Optional[str] = None
        _rs = self._routing_config.get("routing.source")
        if isinstance(_rs, str) and _rs:
            self.routing_source = _rs
        elif self._routing_config:
            logger.warning(
                "GH-325: mempalace_routing is missing the required "
                "routing.source marker — wing routing is in no-op fallback "
                "mode (writes succeed but are unresolvable by drawer/room "
                "queries). Inject 'routing.source: chroma' (auto_bootstrap / "
                "auto_init do this automatically)."
            )

        wing_map_raw = self._routing_config.get("wing_map", None)
        if isinstance(wing_map_raw, dict) and wing_map_raw:
            # Build a case-insensitive lookup table: uppercase key → value.
            self._wing_map: Dict[str, str] = {
                k.upper(): v for k, v in wing_map_raw.items()
            }
        else:
            # AC-R1.2 / AC-R3.1: use built-in defaults when missing or empty.
            self._wing_map = dict(self._WING_MAP_DEFAULT)

        room_map_raw = self._routing_config.get("room_map", None)
        if isinstance(room_map_raw, dict) and room_map_raw:
            self._room_map: Dict[str, str] = {
                k.upper(): v for k, v in room_map_raw.items()
            }
        else:
            self._room_map = dict(self._ROOM_MAP_DEFAULT)

        # Fallback local cache — profile-scoped when possible.
        if "cache_dir" in self.config:
            cache_path = str(self.config["cache_dir"])
        elif self._profile_name:
            # Use the profile's own home so each Hermes agent stores to its
            # own directory and never cross-contaminates another's cache.
            from memchorus.hermes_home import profile_home

            _ph = profile_home(self._profile_name)
            cache_path = str(_ph / "mempalace_cache")
        else:
            cache_path = str(hermes_home() / "mempalace_cache")
        self._cache_dir = Path(cache_path)
        self._cache_dir.mkdir(parents=True, exist_ok=True)

        # MCP client — created eagerly but does *not* attempt a connection yet.
        # The actual subprocess spawn is deferred until first data-plane use via
        # _ensure_connected().  This keeps instantiation lightweight so that
        # auto_bootstrap probe-only checks and orchestrator wiring don't pay
        # the fork/exec overhead when MCP is unreachable or unused.
        mcp_timeout = float(self.config.get("mcp_timeout", 10))
        self._client = _McpClient(timeout=mcp_timeout, config=self.config)
        self._connected = False

        # If skip_mcp is explicitly set, skip lazy connection entirely.
        if self.config.get("skip_mcp", False):
            self._connected = False

    # --- MemorySource abstract methods ------------------------------------------

    def _active_slug(self) -> Optional[str]:
        """Return the currently-active project slug, or ``None`` outside a project.

        Thin wrapper over ``memchorus.orientation._resolve_project`` (the same
        resolver :meth:`~memchorus.orchestrator.MemoryOrchestrator._resolve_active_project_slug`
        and :func:`memchorus.checkpoint.write_checkpoint` already use), so the
        write path tags drawers with the identical slug the read path later
        binds on — ``closet_bound_result(result, active_project)``'s primary
        signal is ``result["project"] == active_project`` (see
        :mod:`memchorus.relevance_engine`).

        *A3* in Active-Project-Detection-Design.md §7: stamping this mark at
        write time is the one schema change that makes the binding predicate's
        primary signal work for *newly-written* drawers (previously only the
        keyed-record namespace and project-named wing were populated).

        Never raises — any failure (missing module, exception inside the
        resolver) returns ``None`` so ``save()`` keeps working. Lowercased for
        case-insensitive comparison against the read-path slug.
        """
        try:
            import os as _os  # local import; os is also top-level in this module
            from memchorus import orientation as _orientation

            slug = _orientation._resolve_project(_os.environ.get("HERMES_KANBAN_TASK"))
            if not slug:
                return None
            slug = str(slug).strip().lower()
            return slug or None
        except Exception:
            return None

    def save(self, key: str, value: Any) -> bool:
        """Persist the memory.  Tries MCP first; falls back to local cache.

        IMPL #166: extract ``source_file`` from the payload dict (if present)
        and forward it to the MCP server so the drawer's provenance metadata
        is non-empty end-to-end.
        """
        content = self._to_str(value)

        # Extract category from payload for wing routing (§1).
        # AutoStorageEngine attaches ``category`` / ``significance`` keys in the
        # value dict (lines 256-260 of auto_storage_engine.py).
        category = None
        # IMPL #166: provenance — extract source_file if the payload carries one.
        # The MCP server already accepts and stores this param; previously it was
        # never populated so drawers always had empty provenance.
        source_file = None
        if isinstance(value, dict):
            category = value.get("category", None) or value.get("significance", None)
            source_file = value.get("source_file", None)
            # Coerce blank strings to None so the fallback engages.
            if source_file is not None and not str(source_file).strip():
                source_file = None
            # Fall back to a key-derived locator if the payload has no explicit
            # source_file but the key encodes an origin (e.g. a file path or
            # session ID).  This guarantees non-empty provenance even when the
            # caller only set a key.
            if not source_file and key:
                source_file = str(key)
        else:
            # Non-dict value: no payload dict to pull provenance from, so the
            # key is the non-empty provenance locator.
            if key:
                source_file = str(key)

        wing = self._resolve_wing(category)

        # A3 (Active-Project-Detection-Design.md §7): stamp the active project
        # slug on the drawer at write time.  ``closet_bound_result``'s primary
        # signal is ``result["project"] == active_project`` — previously only
        # the keyed-record namespace and project-named wing were populated, so
        # the binding predicate's primary branch never fired for fresh writes.
        # Compute *once* and forward to both the MCP write and the local cache
        # mirror, so the read path (``search``) can re-emit it as an entry key.
        # Never raises: the resolver wrapper falls back to ``None`` on any
        # failure, in which case the mark is simply absent (the keyed-namespace
        # ``startswith(project)`` signal in ``closet_bound_result`` still binds).
        active_slug = self._active_slug()

        if self._ensure_connected() and self._client.is_alive:
            # §2 Room selection by significance category (AC-R2.1-2.4)
            cat_room = self._categorize_room(value, room_map=self._room_map)
            # AC-R2.3: raw string keys without category metadata fall back to legacy hashing
            if cat_room == "general":
                room = self._key_to_room(key)
            else:
                room = cat_room
            ok = self._client.add_drawer(
                wing=wing,
                room=room,
                content=content,
                source_file=source_file,
                **({"project": active_slug} if active_slug else {}),
            )
            if ok:
                # Mirror locally for resilience.  Pass the same slug so the
                # local JSON payload carries the mark even if MCP is later
                # down and the local path is the only source for search.
                self._cache_locally(key, value, project=active_slug)
                # #360 — mirror into the wing-scoped collection so the
                # provisioned structure stays populated in steady state, not
                # just at bootstrap.  Best-effort: a mirror failure never
                # fails the save.
                self._sync_wing_collection(
                    wing=wing, room=room, content=content, source_file=source_file
                )
                return True

        # MCP unavailable or call failed -> local cache only.
        return bool(self._cache_locally(key, value, project=active_slug))

    def _sync_wing_collection(self, *, wing: str, room: str,
                             content: str, source_file: Optional[str]) -> None:
        """: #360 — best-effort mirror of a confirmed MCP save into the
        wing-scoped collection (the structure PR #361 provisions).

        Contract:

        - Never raises — a mirror failure must not sink the save; the primary
          store (MCP drawer + local cache mirror) is authoritative.
        - Idempotent — rows are upserted under a deterministic id derived
          from (wing, room, content), so re-saves and the bootstrap backfill
          converge on the same row instead of duplicating.
        - Uses the mempalace backend, exactly like
          :mod:`memchorus.auto_provision` — one writer discipline, embedder
          identity stays mempalace-owned.
        - Disabled with ``MEMCHORUS_WING_SYNC=0`` (debugging / tight boxes).
        - Warns at most once per process (avoid log storms on a permanently
          unavailable store).
        """
        if os.environ.get("MEMCHORUS_WING_SYNC", "1") == "0":
            return
        try:
            from memchorus import populate_wings  # noqa: PLC0415
            backend, palace = populate_wings.get_backend_and_palace(
                profile=self._profile_name or None
            )
            target = populate_wings.wing_target_collection(wing)
            col = backend.get_or_create_collection(palace, target)
            col.upsert(
                documents=[content],
                ids=[populate_wings.stable_drawer_id(content, wing, room)],
                metadatas=[{
                    "wing": target,
                    "room": room,
                    "added_by": "memchorus-save",
                    "source_file": (str(source_file)[:200] if source_file else "memchorus-save"),
                }],
            )
        except Exception as exc:
            state = _wing_sync_state()
            if not state["warned"]:
                state["warned"] = True
                try:
                    logger = logging.getLogger(__name__)
                    logger.warning(
                        "wing-collection sync skipped (primary save unaffected): %s", exc
                    )
                except Exception:
                    pass

    def retrieve(self, key: str, fallback: str = "none") -> Optional[Any]:
        """Look up the memory in the local cache.  Returns the cached value,
        or the :data:`RETRIEVE_MISS` sentinel if the key is not present.

        GAP044 fix: The local JSON cache is authoritative — it stores the exact
        value that ``save()`` received via ``self._cache_locally(key, value)``.
        Since ``save()`` mirrors to both MCP and local cache, a cached JSON file
        is definitive proof the key was genuinely stored through MemChorus.

        We return the cached value directly without querying MCP, which eliminates:

        - **Fabricated data:** MCP returning semantically similar but wrong hits.
        - **Type corruption (dict→string):** MCP ``_from_str`` on non-JSON content
          producing a raw string instead of the original dict type.

        #221 three-outcome read contract:

        * key present, body non-empty → the body (unchanged)
        * key present, body empty     → the empty value (``""`` / ``{}``) — NOT the
          sentinel; an empty stored body is a legitimate value, not an absence
        * key NOT in the local cache  → :data:`RETRIEVE_MISS`, a distinguishable
          sentinel (not a bare ``None``), so callers can tell "cold — re-fetch me"
          from "never existed"

        ``fallback``:

        * ``"none"`` (default)   — local cache only; on a miss return
          :data:`RETRIEVE_MISS`.
        * ``"live"``             — on a local-cache miss, call the per-source
          override ``_refetch_live(key)`` (or :meth:`_refetch_live`) and return
          its result when non-empty; otherwise still return
          :data:`RETRIEVE_MISS`.  A warm hit always wins and bypasses the live
          path, so round-trip tests asserting ``result == payload`` stay green.
          Never raises — any error in the refetch path degrades to
          :data:`RETRIEVE_MISS`.
        """
        # GH-330 / GH-329: a pointer key travels in the *flat* form in the
        # injected ``retrieve`` directive but is written to the local cache in
        # the *drawer-store* form (``decision-<sha>`` vs ``DECISION_<sha>``).
        # Probe every cross-form variant so either form resolves — the single
        # exact-filename probe is what produced the structural 404.
        for variant in _cache_key_variants(key):
            filepath = self._cache_dir / f"{variant}.json"
            if not filepath.exists():
                continue
            try:
                with open(filepath) as f:
                    data = json.load(f)
                # A3/A4: if this was written under an active project, the payload
                # carries the ``_memchorus_project_mark`` wrapper — unwrap to the
                # inner value so the round-trip test (save→retrieve) sees the
                # original object, not the wrapper.  Bare files (no marker) are
                # returned as-is, preserving every pre-project-mark layout.
                value = self._unwrap_local_payload(data)
                if value is not None:
                    # Any non-null stored value is a HIT — including the
                    # legitimate empties ("" / {} / []), which are real values,
                    # not absences (#221 three-outcome contract).
                    return value
                # Cached file holds JSON ``null`` — nothing was stored for this
                # key, so treat as a cold miss (checked below for fallback).
            except Exception:
                # Corrupt cache file — treat as cold.
                pass
        # Cold: the key is not present in the local cache (or is unreadable).
        if fallback == "live":
            try:
                live = self._refetch_live(key)
                if live is not None and live != "" and live != {}:
                    return live
            except Exception as e:
                logger.debug(
                    "mempalace: fallback live refetch failed for %r: %s", key, e
                )

        # When MemPalace falls back to its local cache the actual flat-file
        # memories live at ~/.hermes/profiles/<profile>/memories/*.json —
        # managed by HermesDefaultMemorySource.  If we still have nothing,
        # try that source so we don't report "not found" when the file
        # exists on disk but is only absent from our cache.
        #
        # GH-330: route the flat-store probe to *this source's* profile leaf
        # (``profile_name`` from config) instead of the ambient env profile.
        # A standalone ``memchorus-recall retrieve --profile X`` builds its
        # source with ``profile_name=X``; the cache_dir is already X-scoped
        # (see __init__), so the flat-store fallback must be too — otherwise
        # it cold-misses against the reader's own leaf and re-fetches live.
        try:
            from memchorus.hermes_memory_source import HermesDefaultMemorySource
            if self._profile_name:
                from memchorus.hermes_home import profile_home

                hms = HermesDefaultMemorySource(
                    data_dir=str(profile_home(self._profile_name) / "memories")
                )
            else:
                hms = HermesDefaultMemorySource(data_dir=None)
            val = hms.retrieve(key)
            if val is not None:
                return val
        except Exception:
            pass

        return RETRIEVE_MISS

    def _refetch_live(self, key: str) -> Any:
        """Per-key live re-fetch hook used by ``retrieve(..., fallback="live")``.

        Default implementation asks the live ``search`` surface for ``key`` and
        returns the body of the first usable hit, so a valid-but-cold pointer can
        be re-landed from the live source behind it — implementing the recall
        directive "re-fetch the live source before treating it as absent" that
        was previously unreachable because this hook returned ``None``.

        Returns ``None`` (so the caller falls back to :data:`RETRIEVE_MISS`)
        when the live surface has nothing for the key.  Never raises — any
        error degrades to ``None`` so ``retrieve()``'s three-outcome contract
        holds.

        Subclasses or a test harness may override this (or monkey-patch an
        instance attribute) to point at a different live source; ``retrieve()``
        only requires a non-empty value to be returned for the hit to win.
        """
        try:
            hits = self.search(key, limit=5)
        except Exception as e:  # noqa: BLE001 - refetch must never raise
            logger.debug("mempalace: _refetch_live search(%r) failed: %s", key, e)
            return None
        if not hits:
            return None
        for hit in hits:
            body = hit.get("content") if isinstance(hit, dict) else hit
            if body not in (None, "", {}):
                return body
        return None

    def search(
        self,
        query: str,
        limit: int = 10,
        *,
        wing: Optional[str] = None,
        room: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Search across MCP + local cache, deduplicating by key.

        §6 AC-R6.3: Optional wing/room filters for targeted recall.
        When neither is specified, searches across all wings (full recall).
        """
        results: List[Dict[str, Any]] = []
        seen_keys: set = set()

        # (#184) AC3 recovery probe: `_ensure_connected()` is itself the
        # re-availability check — on a fresh call it attempts one reconnect
        # when the live path is down, so a MemPalace server that recovered
        # mid-session is picked back up automatically (the "re-sync" the issue
        # calls out: "no re-sync / re-availability check is attempted before
        # the next recall"). `skip_mcp` config (default False) toggles this
        # off for callers where the reconnect cost is material. If the probe
        # still fails, we fall through to the local cache serve below and mark
        # the hits as local-fallback.
        mcp_alive = self._ensure_connected() and self._client.is_alive

        if mcp_alive:
            mp_results = self._client.search(
                query=query, limit=limit, wing=wing, room=room
            )
            if mp_results:
                min_score = self._resolve_min_recall_score()
                for r in mp_results:
                    r_wing = r.get("wing", "unknown") if isinstance(r, dict) else None
                    r_room = r.get("room", "unknown") if isinstance(r, dict) else None
                    comp_key = f"{r_wing}/{r_room}" if r_wing and r_room else query

                    content_val = (
                        r.get("text", "") or r.get("content", str(r))
                        if isinstance(r, dict)
                        else str(r)
                    )
                    entry: Dict[str, Any] = {
                        "key": comp_key,
                        "content": self._from_str(str(content_val)),
                        # (#184) AC1: Served from the live MemPalace graph —
                        # the hit was produced this call by a connected MCP
                        # backend. Downstream consumers (relevance engine,
                        # doctor, rendered recall block) distinguish this from
                        # local-fallback cache hits on this field.
                        "source": self.SOURCE_MCP_LIVE,
                    }
                    # A4 (Active-Project-Detection-Design.md §7): re-emit the
                    # drawer's `project` mark (set by the A3 write stamp,
                    # surfaced here from the MCP hit when the MemPalace server
                    # returns it — see A5) AND the drawer's `wing` (present in
                    # the live hit) so the binding predicate's secondary signal
                    # (``drawer.wing`` startswith slug) also has its data.
                    # Both are absent when the server does not return the field
                    # (legacy drawers / pre-A5 servers) — the keyed-namespace
                    # ``startswith(project)`` fallback still binds.
                    if isinstance(r, dict):
                        if r.get("project"):
                            entry["project"] = str(r.get("project"))
                        if r.get("wing"):
                            entry["wing"] = str(r.get("wing"))
                    if "similarity" in r:
                        try:
                            entry["score"] = float(r["similarity"])
                        except (TypeError, ValueError):
                            entry["score"] = 0.0
                    # (#139) Drop weak / off-topic results before injection.
                    # Entries without a score (no similarity reported) are kept —
                    # the floor only applies to scored MCP hits.
                    if "score" in entry and entry["score"] < min_score:
                        continue
                    results.append(entry)
                    seen_keys.add(comp_key)

        # Also search local cache. Only entries NOT already served by the live
        # path are served here — and they carry the distinctive local-fallback
        # marker (#184 AC1) so a consumer can tell stale cache from live graph.
        try:
            for filename in os.listdir(self._cache_dir):
                if len(results) >= limit:
                    break
                if not filename.endswith(".json"):
                    continue
                lo_key = filename[:-5]
                if query.lower() not in lo_key.lower():
                    continue
                content = self._retrieve_local(lo_key)
                if content is None or lo_key in seen_keys:
                    continue
                local_entry = {
                    "key": lo_key,
                    "content": content,
                    # (#184) AC1: Served from the local fallback cache — the
                    # live MemPalace MCP backend was unreachable (or returned
                    # nothing) for this hit, so it came from a local file
                    # snapshot. Marked distinctly so an agent / operator can
                    # tell stale-cache content apart from live graph content
                    # (see DEGRADATION_NOTE in hooks.py).
                    "source": self.SOURCE_LOCAL_FALLBACK,
                }
                # A4 (Active-Project-Detection-Design.md §7): re-emit the
                # drawer's `project` mark stored by the A3 write stamp (in the
                # `{"value": ..., "project": ...}` wrapper `_cache_locally`
                # writes when `save` passes the active slug).  Read straight
                # from the raw wrapper so we don't mutate `_retrieve_local`'s
                # contract — it still returns just the value.
                raw_path = self._cache_dir / filename
                try:
                    if raw_path.exists():
                        with open(raw_path) as _f:
                            _raw = json.load(_f)
                        if isinstance(_raw, dict) and _raw.get("project"):
                            local_entry["project"] = str(_raw["project"])
                except Exception:
                    pass
                results.append(local_entry)
                seen_keys.add(lo_key)
        except Exception:
            pass

        return results[:limit]

    def recall_kg(
        self,
        entity: str,
        hops: int = 1,
        limit: int = 10,
        relations: Optional[List[str]] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """Knowledge-Graph recall for a named entity (IMPL #167).

        Distinct from ``search``: this is *entity / relationship* recall, not
        text similarity. It walks the MemPalace Knowledge Graph out from
        *entity* (bounded to 0–2 hops, at most *limit* relations) and returns
        the relations as search-shaped dicts so the orchestrator can fold them
        into a ranked result list.

        Each returned dict carries:

        - ``key``     stable identity — the relation triple
                      ``"<from> --[<predicate>]--> <to>"``
        - ``content`` the full relation fact dict (from/to/predicate/
                      confidence/direction/valid_from/valid_to)
        - ``source``  this source's name
        - ``channel`` the literal string ``"kg"`` so consumers can tell KG
                      relations apart from vector/keyword hits
        - ``score``   the relation's ``confidence`` when present, else 1.0

        Returns ``None`` when the MemPalace MCP server is unreachable (no seed
        facts could be fetched) — the orchestrator treats ``None`` as
        ``no data`` for this channel and simply omits it from the recall set,
        leaving the vector/keyword channels untouched.
        """
        if not (self._ensure_connected() and self._client.is_alive):
            return None

        subgraph = self._client.kg_subgraph(
            entity=entity,
            hops=hops,
            limit=limit,
            relations=relations,
        )
        if subgraph is None:
            return None

        relations = subgraph.get("relations") or []
        out: List[Dict[str, Any]] = []
        seen: Set[str] = set()
        for rel in relations:
            if not isinstance(rel, dict):
                continue
            from_e = str(rel.get("from", ""))
            to_e = str(rel.get("to", ""))
            pred = str(rel.get("predicate") or "related_to")
            key = f"{from_e} --[{pred}]--> {to_e}"
            if key in seen:
                continue
            seen.add(key)
            try:
                confidence = float(rel.get("confidence", 1.0))
            except (TypeError, ValueError):
                confidence = 1.0
            out.append(
                {
                    "key": key,
                    "content": dict(rel),
                    # (#184) recall_kg is a live-only channel (gated on an alive
                    # MCP connection) — stamp it as served from the live graph,
                    # consistent with the vector/keyword recall path above.
                    "source": self.SOURCE_MCP_LIVE,
                    "channel": "kg",
                    "score": confidence,
                }
            )
        return out

    @property
    def is_available(self) -> bool:
        """True if MCP is alive *or* the local cache dir is writable.

        Worst case the source stays available in local-fallback mode so the
        orchestrator keeps working.
        """
        if self._connected and self._client.is_alive:
            return True
        try:
            return self._cache_dir.exists() and os.access(
                str(self._cache_dir), os.R_OK | os.W_OK
            )
        except Exception:
            return False

    def get_source_info(self) -> Dict[str, Any]:
        mcp_up = self._connected and self._client.is_alive
        return {
            "name": self._name,
            "type": "mempalace",
            "available": self.is_available,
            "mcp_connected": mcp_up,
            "fallback_dir": str(self._cache_dir),
            "python_bin": getattr(self._client, "_python_bin", "unknown"),
            "description": (
                "MemPalace MCP (live)" if mcp_up else "MemPalace (local fallback)"
            ),
            "version": "2.1",
        }

    def status_report(self, active_project: Optional[str] = None) -> Dict[str, Any]:
        """Return a compact corpus / closet diagnostic payload.

        (#209 / #206) Combines two read-only signals so the agent can answer
        "what is my palace skewed toward, and did the cloak apply?"::

            {
              "active_project": "acme",               # slug or None
              "closet": {"queries_seen": N, "queries_with_active_project": L,
                          "bound_results_surfaced": M},
              "top_wings": [{"wing": "acme", "drawers": 12}, ...],   # if available
              "total_drawers": 1234,
              "source": "mempalace",
              "status": "ok" | "no_orchestrator" | "partial",
              "reason": "..."                          # only on non-ok
            }

        Never raises for the *expected* failure modes (no orchestrator
        registered, MCP down) — those are reported via ``status`` + ``reason``
        so the caller can emit ``--status`` with exit 0 (a diagnostic, not a
        failure) and ``--json`` can be consumed by a gate.
        """
        from memchorus.relevance_engine import _closet_stats

        report: Dict[str, Any] = {
            "active_project": active_project,
            "closet": _closet_stats(),
            "top_wings": [],
            "total_drawers": 0,
            "source": self._name,
            "status": "partial",
            "reason": "",
        }

        # Try the local cache first (always available; cheap).
        try:
            cache_dir = getattr(self, "_cache_dir", None)
            if cache_dir is not None:
                wings: Dict[str, int] = {}
                total: int = 0
                import os as _os

                # Walk the cache dir; each subdirectory named after a wing
                # holds one drawer per file (the MemPalace layout uses
                # <root>/<wing>/<room>/ for live data).
                for wing_name in sorted(_os.listdir(str(cache_dir))):
                    wing_path = _os.path.join(str(cache_dir), wing_name)
                    if not _os.path.isdir(wing_path):
                        continue
                    # Count drawers as any file under this wing (recursive).
                    drawer_count = 0
                    for root, _dirs, files in _os.walk(wing_path):
                        drawer_count += sum(1 for f in files if not f.startswith("."))
                    if drawer_count > 0:
                        wings[wing_name] = drawer_count
                        total += drawer_count
                if wings:
                    top = sorted(wings.items(), key=lambda kv: -kv[1])[:5]
                    report["top_wings"] = [{"wing": w, "drawers": n} for w, n in top]
                    report["total_drawers"] = total
                    report["status"] = "ok"
        except Exception as exc:  # pragma: no cover - defensive
            report["reason"] = f"local cache scan failed: {exc}"

        return report

    @property
    def name(self) -> str:
        return self._name

    # --- internal helpers -----------------------------------------------------------

    @staticmethod
    def _to_str(value: Any) -> str:
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value)
        except (TypeError, ValueError):
            return str(value)

    def _resolve_min_recall_score(self) -> float:
        """Effective recall floor, overridable via ``config['min_recall_score']``.

        Mirrors ``HermesMemorySource`` / ``SessionSearchMemorySource`` so the
        MemPalace source honours the same threshold contract. (#139)
        """
        return self.config.get("min_recall_score", self.MIN_RECALL_SCORE)

    @staticmethod
    def _from_str(text: str) -> Any:
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError, ValueError):
            return text

    @staticmethod
    def _key_to_room(key: str) -> str:
        """Convert a memory key into a MemPalace room slug (legacy path).

        Used for backward compat when category metadata is unavailable.
        """
        sanitized = key.lower().strip()
        sanitized = re.sub(r"[^a-z0-9]", "-", sanitized)
        parts = [p for p in sanitized.split("-") if p]
        return "-".join(parts)[:128]

    @staticmethod
    def _categorize_room(
        memory: Any, *, room_map: Optional[Dict[str, str]] = None
    ) -> str:
        """Derive a semantic room slug from the memory payload category (§2).

        Inspects ``category`` / ``significance`` metadata on the value.
        Falls back to ``general`` when neither field is present or unknown.

        AC-R2.1: Payloads with a category/significance dict key use that.
        AC-R2.2: Room slugs are deterministic per category.
        AC-R2.3: No metadata → fallback to 'general'.
        AC-R2.4: Lowercase hyphen-separated slugs.

        Returns the room slug string.
        """
        lookup = room_map or dict(_DEFAULT_ROOM_MAP)

        if not isinstance(memory, dict):
            return lookup.get("DEFAULT", "general")

        # Try multiple metadata paths where the category might live
        raw_cat = memory.get("category") or memory.get("significance")

        # AutoStorageEngine wraps significance in a nested dict
        if not raw_cat:
            meta = memory.get("metadata", {}) or {}
            if isinstance(meta, dict):
                sig = meta.get("significance", {})
                if isinstance(sig, dict):
                    raw_cat = sig.get("category")

        # If significance is a string, use it directly
        if not raw_cat and isinstance(memory.get("significance"), str):
            raw_cat = memory["significance"]

        if raw_cat:
            upper = str(raw_cat).upper()
            slug = lookup.get(upper)
            if isinstance(slug, (list, tuple)):
                # GH-297: room maps may carry room *lists* (auto_init template
                # shape) — use the first room as the canonical slug.
                slug = slug[0] if slug else None
            if slug:
                return str(slug).strip().lower()

        # Unknown category or no category → DEFAULT / general
        return lookup.get("DEFAULT", "general")

    @staticmethod
    def _resolve_wing_from_payload(payload: Any) -> str:
        """Extract wing from cached payload metadata (section 6 AC-R6.1).

        Used by retrieve() to determine which wing a memory was saved to
        when category info exists in the local cache copy.
        Falls back to default wing if no category metadata found.
        """
        if not isinstance(payload, dict):
            return _DEFAULT_WING_MAP.get("DEFAULT", "memchorus")

        # Same extraction paths as save() for consistency
        cat = payload.get("category") or payload.get("significance")
        if not cat:
            meta = payload.get("metadata", {}) or {}
            if isinstance(meta, dict):
                sig = meta.get("significance", {})
                if isinstance(sig, dict):
                    cat = sig.get("category")
        if not cat and isinstance(payload.get("significance"), str):
            cat = payload["significance"]

        if cat:
            upper = str(cat).upper()
            wing = _DEFAULT_WING_MAP.get(upper)
            if wing:
                return wing

        return _DEFAULT_WING_MAP.get("DEFAULT", "memchorus")

    def _resolve_wing(self, category: Optional[str] = None) -> str:
        """Resolve the target MemPalace wing for a given significance category.

        Look up *category* (case-insensitive) in ``self._wing_map``.  When the
        category is not found — or it was ``None``/empty — fall through to the
        map's ``DEFAULT`` entry, and if that doesn't exist either, return the
        original hard-coded fallback ``"memchorus"`` for backward compat (AC-R1.2).

        GH-297 (profile-prefixed wing maps):
        ``auto_init._build_wing_map()`` writes profile-prefixed keys such as
        ``cthugha_DECISION`` (values are room lists).  Resolution therefore:

        1. tries the bare category (``DECISION``) first — user/custom maps and
           the built-in defaults use bare keys;
        2. then the profile-prefixed form (``CTHUGHA_DECISION``) when a
           profile name was injected via config (``profile_name``);
        3. a *list* value (the auto_init room-list template shape) is not a
           wing name — it is normalised to the canonical shared writer wing
           for that category (``memchorus_decisions`` /
           ``memchorus_learning`` / ``memchorus_general`` /
           ``memchorus_workspace``), matching the ``_DEFAULT_WING_MAP`` table
           and the ``wing_isolation`` namespace.

        Parameters
        ----------
        category :
            Significance category string (e.g. ``"DECISION"``, ``"LEARNING"``)
            or anything falsy to trigger the default path.

        Returns
        -------
        str  — a wing name such as ``"memchorus_decisions"`` or
               ``"memchorus_general"``.
        """
        if not category:
            return self._wing_map.get(
                "DEFAULT",
                "memchorus",  # AC-R1.2 final safety fallback
            )

        upper = str(category).strip().upper()

        hit = self._wing_map.get(upper, None)
        if hit is None and self._profile_name:
            # GH-297: profile-prefixed key from auto_init._build_wing_map().
            hit = self._wing_map.get(f"{self._profile_name.upper()}_{upper}", None)
        if not hit:
            # AC-R3.3: unknown key → default mapping, not crash.
            return self._wing_map.get("DEFAULT", "memchorus")

        if isinstance(hit, (list, tuple)):
            # GH-297: auto_init template values are room lists, not wing
            # names — normalise to the canonical shared writer wing for the
            # category (same table as the built-in defaults).
            canonical = self._WING_MAP_DEFAULT.get(
                upper,
                self._WING_MAP_DEFAULT.get("DEFAULT", "memchorus"),
            )
            return canonical
        return str(hit)

    _CACHE_WRAPPER_MARKER = "_memchorus_project_mark"

    def _cache_locally(
        self, key: str, value: Any, project: Optional[str] = None
    ) -> bool:
        """Write to the local JSON cache (fallback / resilience).

        ``project`` (A3, Active-Project-Detection): when provided, the JSON
        payload is wrapped as
        ``{"value": <value>, "project": <slug>, "_memchorus_project_mark": true}``
        so the read path (:meth:`retrieve`, :meth:`_retrieve_local`) can detect
        the wrapper and unwrap it, AND the search path can re-emit the mark.
        When ``project`` is ``None`` the file contains the bare value (the same
        layout every existing caller and test already uses), so those consumers
        see no change.

        The marker key distinguishes a wrapped payload from a user value that
        happens to be a dict with ``value`` and ``project`` keys of its own —
        only the marker-bearing shape is unwrapped.
        """
        try:
            filepath = self._cache_dir / f"{key}.json"
            if project is not None:
                payload = {
                    "value": value,
                    "project": project,
                    self._CACHE_WRAPPER_MARKER: True,
                }
            else:
                payload = value
            with open(filepath, "w") as f:
                json.dump(payload, f)
            return True
        except Exception:
            return False

    @staticmethod
    def _unwrap_local_payload(data: Any) -> Any:
        """Return the cached value from local JSON content, unwrapping the
        A3/A4 project-mark wrapper if and only if the marker key is present.

        Non-wrapper shapes (bare value, or a user dict that lacks the marker)
        are returned as-is, so existing payloads that predate the wrapper are
        untouched.
        """
        if isinstance(data, dict) and data.get(
            MemPalaceMemorySource._CACHE_WRAPPER_MARKER
        ):
            return data.get("value")
        return data

    def _retrieve_local(self, key: str) -> Optional[Any]:
        """Read from the local JSON cache, unwrapping A4-shape payloads.

        Delegates the unwrap decision to :meth:`_unwrap_local_payload` so a
        wrapper-bearing file returns its inner value and a legacy bare file
        returns its content unchanged.
        """
        filepath = self._cache_dir / f"{key}.json"
        if filepath.exists():
            try:
                with open(filepath) as f:
                    data = json.load(f)
                return self._unwrap_local_payload(data)
            except Exception:
                pass
        return None

    # ------------------------------------------------------------------
    # Proactive methods (spec §Triggered behaviour – chorus-wide invocation)
    # ------------------------------------------------------------------

    def proactive_check(
        self, context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Search MemPalace for memories relevant to the pending action.

        Uses a simple keyword query built from whatever values appear in *context*.
        Falls back to local cache when MCP is unavailable.
        """
        if not context:
            return {
                "status": "ready",
                "found_memories": 0,
                "source": self._name,
                "mcp_connected": self._connected and self._client.is_alive,
            }

        query = " ".join(str(v) for v in context.values() if v)
        findings: List[Dict[str, Any]] = []

        # Try MCP first.
        if self._ensure_connected() and self._client.is_alive:
            mp_hits = self._client.search(query=query, limit=5)
            if mp_hits:
                for r in isinstance(mp_hits, list) and mp_hits or []:
                    content_val = (
                        r.get("content", str(r)) if isinstance(r, dict) else str(r)
                    )
                    findings.append(
                        {
                            "key": "mempalace_hit",
                            "content": self._from_str(str(content_val)),
                        }
                    )

        # Also try local cache.
        cache_hits = []
        for f in self._cache_dir.glob("*.json"):
            if any(word in f.stem.lower() for word in query.lower().split()):
                val = self._retrieve_local(f.stem)
                if val is not None:
                    cache_hits.append({"key": f.stem, "content": val})

        return {
            "status": "ready",
            "found_memories": len(findings) + len(cache_hits),
            "source": self._name,
            "mcp_connected": self._connected and self._client.is_alive,
            "recommendations": findings + cache_hits,
        }

    def proactive_save(
        self, key: str, value: Any, context: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Save a memory after an action completes.

        Always writes to local cache for reliability; also attempts MCP push
        when the live server is available. Returns True as soon as *any*
        persistence path succeeds (graceful degradation per spec).
        """
        ok = self.save(key, value)

        if ok and context:
            action_key = f"proactive_{key}"
            self._cache_locally(
                action_key,
                {
                    "action": "proactive_save",
                    "memory_key": key,
                    "context": context,
                    "source": self._name,
                },
            )

        return ok

    def delete(self, key: str) -> bool:
        """Remove a memory identified by *key*.

        Tries MCP ``mempalace_delete_drawer`` first (requires knowing the drawer_id).
        As a fallback strategy we remove the local cache copy.  Returns ``True`` when
        at least one persistence path reported success, ``False`` otherwise.
        """
        deleted = False

        # Attempt MCP deletion — search for the drawer that matches this key
        if self._ensure_connected() and self._client.is_alive:
            try:
                hits = self._client.search(query=key, limit=5)
                if not isinstance(hits, list):
                    hits = []
            except Exception:  # noqa: BLE001 — graceful degradation on MCP unavailability
                hits = []
            for hit in hits:
                if not isinstance(hit, dict):
                    continue
                # Check if this hit matches our key
                hit_key = (hit.get("key", "") or "").lower()
                if key.lower() == hit_key:
                    drawer_id = hit.get("drawer_id") or hit.get("id")
                    if drawer_id:
                        try:
                            result = self._client.call_tool(
                                "mempalace_delete_drawer",
                                {"drawer_id": str(drawer_id)},
                            )
                            if result is not None:
                                deleted = True
                                break
                        except Exception:  # noqa: BLE001 — graceful degradation
                            pass

        # Always remove the local cache copy regardless of MCP outcome
        local_ok = False
        try:
            filepath = self._cache_dir / f"{key}.json"
            if filepath.exists():
                filepath.unlink()
                local_ok = True
        except Exception:
            pass

        return deleted or local_ok
